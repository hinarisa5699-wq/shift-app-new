/**
 * シフト自動作成くん - メインJavaScript
 * カレンダー描画・シフト生成・休み希望管理
 */

/* ============================================
   グローバル変数
   ============================================ */
let currentGenerationId = null;
let isGenerating = false;
let currentYear = null;
let currentMonth = null;
let currentStaffList = [];

/* ============================================
   CSRF トークン管理
   ============================================ */
function getCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
}

/**
 * 更新系APIの応答を検証する。失敗時はサーバーのメッセージをそのまま投げる。
 * CSRFトークン切れ（ページを開きっぱなしにすると起きる）は原因が分かるよう
 * 案内したうえでページを再読み込みし、次の操作が通る状態に戻す。
 */
function ensureUpdateOk(response) {
    if (response.ok) return null;
    return response.json().catch(() => ({})).then(j => {
        if (j.csrf_error) {
            alert(j.error || 'セキュリティトークンの有効期限が切れました。ページを再読み込みします。');
            location.reload();
            return null;
        }
        throw new Error(j.error || '更新失敗');
    });
}

function fetchWithCsrf(url, options = {}) {
    const headers = options.headers || {};
    if (!headers['Content-Type']) {
        headers['Content-Type'] = 'application/json';
    }
    headers['X-CSRFToken'] = getCsrfToken();
    return fetch(url, { ...options, headers });
}

/* ============================================
   配置タイプの定義
   ============================================ */
const ASSIGNMENT_MAP = {
    // 役員の休み（自動作成では勤務を入れず、休みだけ手入力する）
    exec_off:      { label: '休',              badgeClass: 'badge-off'      },
    day_pattern1:    { label: 'デイ8:30-17:30',  badgeClass: 'badge-day-full'  },
    day_pattern2:    { label: 'デイ9:00-16:00',  badgeClass: 'badge-day-p2'   },
    day_pattern3:    { label: 'デイ午前8:30-12:30', badgeClass: 'badge-day-am'   },
    day_pattern4:    { label: 'デイ午後13:30-17:30', badgeClass: 'badge-day-pm' },
    day_pattern5:    { label: 'デイ午後12:30-16:30', badgeClass: 'badge-day-pm' },
    early:           { label: '早番7:30-16:30',  badgeClass: 'badge-day-full' },
    late:            { label: '遅番9:30-18:30',  badgeClass: 'badge-day-p2'   },
    nurse_short:     { label: '看護9:30-13:30',  badgeClass: 'badge-visit-am' },
    visit_am:        { label: '訪問午前のみ',     badgeClass: 'badge-visit-am'  },
    visit_pm:        { label: '訪問午後のみ',     badgeClass: 'badge-visit-pm'  },
    day_p3_visit_pm: { label: '兼務(デイ→訪問)',  badgeClass: 'badge-dual-a'    },
    visit_am_day_p4: { label: '兼務(訪問→デイ)',  badgeClass: 'badge-dual-b'    },
    visit_full:      { label: '終日訪問8:30-17:30', badgeClass: 'badge-visit-pm' },
    cooking_1:      { label: '①6-8',            badgeClass: 'badge-cook-1'    },
    cooking_2:    { label: '②8-13',           badgeClass: 'badge-cook-2'    },
    cooking_3:       { label: '③12-19',          badgeClass: 'badge-cook-3'    },
    cooking_4:       { label: '④6-13',           badgeClass: 'badge-cook-4'    },
    cooking_5:        { label: '⑤9-15',           badgeClass: 'badge-cook-2'    },
    // 旧名の後方互換
    day_am:          { label: 'デイ午前8:30-12:30', badgeClass: 'badge-day-am'   },
    day_pm:          { label: 'デイ午後13:30-17:30', badgeClass: 'badge-day-pm' },
    day_am_visit_pm: { label: '兼務(デイ→訪問)',  badgeClass: 'badge-dual-a'   },
    visit_am_day_pm: { label: '兼務(訪問→デイ)',  badgeClass: 'badge-dual-b'   },
};

// デイ午前に寄与するアサインメント
const DAY_AM_SET = new Set([
    'day_pattern1', 'day_pattern2', 'day_pattern3', 'day_p3_visit_pm',
    'day_am', 'day_am_visit_pm', 'late', 'early',
]);
// デイ午後に寄与するアサインメント
const DAY_PM_SET = new Set([
    'day_pattern1', 'day_pattern2', 'day_pattern4', 'day_pattern5', 'visit_am_day_p4',
    'day_pm', 'visit_am_day_pm', 'early', 'late',
]);
// 訪問午前
const VISIT_AM_SET = new Set(['visit_am', 'visit_am_day_p4', 'visit_am_day_pm', 'visit_full']);
// 訪問午後
const VISIT_PM_SET = new Set(['visit_pm', 'day_p3_visit_pm', 'day_am_visit_pm', 'visit_full']);
// 兼務
const DUAL_SET = new Set(['day_p3_visit_pm', 'visit_am_day_p4', 'day_am_visit_pm', 'visit_am_day_pm']);

// ③ 相談員事務スロットラベル
const DESK_SLOT_LABELS = ['9-11時', '11-13時', '13-15時', '15-17時'];

const DAY_NAMES = ['日', '月', '火', '水', '木', '金', '土'];

/* ============================================
   カレンダーページ初期化
   ============================================ */
function initCalendarPage() {
    const yearSelect = document.getElementById('year-select');
    const monthSelect = document.getElementById('month-select');

    if (!yearSelect || !monthSelect) return;

    const now = new Date();
    const currentYear = now.getFullYear();
    const currentMonth = now.getMonth() + 1;

    for (let y = currentYear - 1; y <= currentYear + 1; y++) {
        const opt = document.createElement('option');
        opt.value = y;
        opt.textContent = y + '年';
        if (y === currentYear) opt.selected = true;
        yearSelect.appendChild(opt);
    }

    monthSelect.value = currentMonth;

    yearSelect.addEventListener('change', () => loadShifts());
    monthSelect.addEventListener('change', () => loadShifts());

    loadShifts();
}

/* ============================================
   シフトデータ読み込み
   ============================================ */
function loadShifts(year, month) {
    const yearSelect = document.getElementById('year-select');
    const monthSelect = document.getElementById('month-select');

    if (!yearSelect || !monthSelect) return;

    year = year || parseInt(yearSelect.value);
    month = month || parseInt(monthSelect.value);

    // 希望の受付は別の月（既定＝翌月）を見るので、シフト表の月には合わせない。
    //   札だけは畳んでいても出したいので、最初の1回はここで取りに行く。
    if (document.getElementById('req-admin-chip') && !requestPanelLoaded) {
        requestPanelLoaded = true;
        loadRequestDeadline();
    }

    showLoading('シフトデータを読み込み中...');

    fetch(`/api/shifts/${year}/${month}`)
        .then(response => {
            if (!response.ok) {
                throw new Error('シフトデータの取得に失敗しました。');
            }
            return response.json();
        })
        .then(data => {
            hideLoading();

            const hasShifts = data.shifts && data.shifts.length > 0;
            const hasWarnings = data.warnings && data.warnings.length > 0;

            currentYear = year;
            currentMonth = month;

            if (hasShifts) {
                currentGenerationId = data.generation_id;
                currentStaffList = data.staff_list || [];
                populateIndividualStaffSelect();
                renderCalendar(data, year, month);
                renderWarnings(data.warnings || []);
                renderConfirmation(data.confirmation);
                showElement('calendar-container');
                showElement('export-buttons');
                document.querySelectorAll('.edit-bar').forEach(showEl);
                renderPalette(data);
                hideElement('no-data-message');
            } else if (hasWarnings) {
                // W-13: シフト0件でも警告があれば表示
                currentGenerationId = data.generation_id;
                renderWarnings(data.warnings);
                renderConfirmation(null);
                hideElement('calendar-container');
                hideElement('export-buttons');
                document.querySelectorAll('.edit-bar').forEach(hideEl);
                hideElement('no-data-message');
            } else {
                currentGenerationId = null;
                renderConfirmation(null);
                hideElement('calendar-container');
                hideElement('export-buttons');
                document.querySelectorAll('.edit-bar').forEach(hideEl);
                hideElement('warnings-container');
                showElement('no-data-message');
            }
        })
        .catch(error => {
            hideLoading();
            hideElement('calendar-container');
            hideElement('export-buttons');
            showElement('no-data-message');
            console.error('Error loading shifts:', error);
        });
}

/* ============================================
   シフト生成
   ============================================ */
function generateShift() {
    const yearSelect = document.getElementById('year-select');
    const monthSelect = document.getElementById('month-select');
    const generateBtn = document.getElementById('generate-btn');

    if (!yearSelect || !monthSelect) return;

    const year = parseInt(yearSelect.value);
    const month = parseInt(monthSelect.value);

    let msg = `${year}年${month}月のシフトを自動生成します。\nよろしいですか？`;
    if (currentGenerationId) {
        msg = `${year}年${month}月のシフトは既に生成済みです。\n再生成すると現在のシフトは上書きされ、元に戻せません。\n\n本当に再生成しますか？`;
    }
    if (!confirm(msg)) {
        return;
    }

    isGenerating = true;
    // W-11: ボタン無効化
    if (generateBtn) {
        generateBtn.disabled = true;
        generateBtn.classList.add('opacity-50', 'cursor-not-allowed');
    }
    showLoading('シフトを生成中...');
    hideElement('calendar-container');
    hideElement('export-buttons');
    hideElement('no-data-message');
    hideElement('warnings-container');

    fetchWithCsrf('/api/generate', {
        method: 'POST',
        body: JSON.stringify({ year: year, month: month }),
    })
        .then(response => {
            // 依頼文30: サーバがHTML(タイムアウト502等)を返した場合に
            // 「Unexpected token '<'」ではなく分かりやすいメッセージにする。
            const ct = response.headers.get('content-type') || '';
            if (!ct.includes('application/json')) {
                // 依頼文34: 400/403はCSRFトークン期限切れ等（時間超過ではない）。
                // 実態に合うメッセージを出し、リロードを促す。
                if (response.status === 400 || response.status === 403) {
                    throw new Error(`セキュリティトークンの有効期限が切れた可能性があります（${response.status}）。ページを再読み込み（リロード）してから、もう一度生成してください。`);
                }
                throw new Error(`サーバーエラー（${response.status}）が発生しました。生成に時間がかかり過ぎた可能性があります。少し待ってから再度お試しください。`);
            }
            if (!response.ok) {
                return response.json().then(err => {
                    throw new Error(err.error || err.message || 'シフト生成に失敗しました。');
                });
            }
            return response.json();
        })
        .then(data => {
            isGenerating = false;
            hideLoading();
            // W-11: ボタン再有効化
            if (generateBtn) {
                generateBtn.disabled = false;
                generateBtn.classList.remove('opacity-50', 'cursor-not-allowed');
            }

            if (data.status === 'success') {
                let msg = `シフトを生成しました。（${data.shift_count || 0}件）`;
                if (data.warning_count > 0) {
                    msg += `\n${data.warning_count}件の警告があります。`;
                }
                alert(msg);
                loadShifts(year, month);
            } else {
                alert('シフト生成に失敗しました: ' + (data.error || data.message || '不明なエラー'));
                showElement('no-data-message');
            }
        })
        .catch(error => {
            isGenerating = false;
            hideLoading();
            // W-11: ボタン再有効化
            if (generateBtn) {
                generateBtn.disabled = false;
                generateBtn.classList.remove('opacity-50', 'cursor-not-allowed');
            }
            showElement('no-data-message');
            alert('エラーが発生しました: ' + error.message);
            console.error('Error generating shift:', error);
        });
}

/* ============================================
   カレンダー描画
   ============================================ */
/* ============================================
   依頼文28: 職員ごとのシフト固定 ON/OFF
   ============================================ */
function toggleShiftFix(staffId, makeFixed) {
    const y = currentYear, m = currentMonth;
    if (!y || !m) return;
    fetchWithCsrf('/api/shift-fix', {
        method: 'POST',
        body: JSON.stringify({ staff_id: staffId, year: y, month: m, fixed: makeFixed }),
    })
        .then(r => r.json())
        .then(res => {
            if (res && res.error) { alert(res.error); loadShifts(y, m); return; }
            // 固定状態は次回の再生成から反映される。表示を更新してチェック状態を確定。
            loadShifts(y, m);
        })
        .catch(() => { alert('固定の切り替えに失敗しました。'); loadShifts(y, m); });
}

/* ============================================
   シフトの手直し（画面で直接編集）
   ============================================ */
let pendingEdits = {};        // "date|staff_id" -> {assignment?, visit_slot?}
let currentShiftData = null;  // 直近に読み込んだ /api/shifts のデータ
let editUndoStack = [];       // 「1つ前に戻す」用（1操作 = 1グループ）
let editBaseline = {};        // 保存済みの内容 "date|staff_id" -> {assignment, visit_slot}
let undoCollector = null;     // 1操作分の変更前の状態を集める
// 駐車場の手直し（ユーザー依頼 2026-11）"date|staff_id" -> "4"/"コイン"/""(外す)
let pendingParking = {};
let pendingBreaks = {};       // "date|staff_id" -> "11:30" / "12:30" / "13:30" / ""(自動に戻す)
let parkingBaseline = {};     // 保存済みの駐車場 "date|staff_id" -> ラベル

function editKey(dateStr, staffId) { return `${dateStr}|${staffId}`; }

function rebuildEditBaseline(data) {
    editBaseline = {};
    (data.shifts || []).forEach(x => {
        editBaseline[editKey(x.date, x.staff_id)] = {
            assignment: x.assignment || '',
            visit_slot: x.visit_slot || null,
        };
    });
    parkingBaseline = {};
    Object.entries(data.parking || {}).forEach(([d, byStaff]) => {
        Object.entries(byStaff || {}).forEach(([sid, label]) => {
            parkingBaseline[editKey(d, Number(sid))] = label || '';
        });
    });
    editUndoStack = [];
    updatePendingBadge();
}

function parkingOf(dateStr, staffId) {
    const byStaff = ((currentShiftData || {}).parking || {})[dateStr] || {};
    return byStaff[String(staffId)] || '';
}

// 駐車場だけを書き換える（記録なし。undo からも使う）
function setParkingLocal(dateStr, staffId, label) {
    currentShiftData.parking = currentShiftData.parking || {};
    const byStaff = currentShiftData.parking[dateStr] = currentShiftData.parking[dateStr] || {};
    if (label) byStaff[String(staffId)] = label;
    else delete byStaff[String(staffId)];
    const key = editKey(dateStr, staffId);
    if ((label || '') === (parkingBaseline[key] || '')) delete pendingParking[key];
    else pendingParking[key] = label || '';
}

function applyLocalParking(dateStr, staffId, label) {
    if (!currentShiftData) return;
    const entry = { kind: 'parking', date: dateStr, staffId: staffId,
                    label: parkingOf(dateStr, staffId) };
    if (undoCollector) undoCollector.push(entry);
    else editUndoStack.push([entry]);
    setParkingLocal(dateStr, staffId, label);
    afterLocalEdit();
}

function parkingText(label) { return label === 'コイン' ? 'コイン' : `P${label}`; }

function cellStateOf(dateStr, staffId) {
    const row = (currentShiftData.shifts || []).find(
        x => x.date === dateStr && x.staff_id === staffId);
    return {
        assignment: row ? (row.assignment || '') : '',
        visit_slot: row ? (row.visit_slot || null) : null,
    };
}

// 変更前の状態を控える（1操作分をまとめて戻せるように）
function recordUndo(dateStr, staffId) {
    const entry = Object.assign({ key: editKey(dateStr, staffId), date: dateStr, staffId: staffId },
                                cellStateOf(dateStr, staffId));
    if (undoCollector) undoCollector.push(entry);
    else editUndoStack.push([entry]);
}

function beginEditGroup(fn) {
    undoCollector = [];
    try { fn(); } finally {
        if (undoCollector.length) editUndoStack.push(undoCollector);
        undoCollector = null;
        updatePendingBadge();
    }
}

// 直前の1操作だけ元に戻す
function undoLastEdit() {
    const group = editUndoStack.pop();
    if (!group || !group.length) { setEditStatus('戻せる操作がありません'); return; }
    group.slice().reverse().forEach(e => {
        if (e.kind === 'parking') { setParkingLocal(e.date, e.staffId, e.label); return; }
        const shifts = currentShiftData.shifts || [];
        const idx = shifts.findIndex(x => x.date === e.date && x.staff_id === e.staffId);
        if (!e.assignment) {
            if (idx >= 0) shifts.splice(idx, 1);
        } else if (idx >= 0) {
            shifts[idx] = Object.assign({}, shifts[idx],
                { assignment: e.assignment, visit_slot: e.visit_slot });
        } else {
            shifts.push({ date: e.date, staff_id: e.staffId,
                          assignment: e.assignment, visit_slot: e.visit_slot });
        }
        syncPendingWithBaseline(e.key, e);
    });
    renderCalendar(currentShiftData, currentYear, currentMonth);
    checkPublicHolidayLocally();
    updatePendingBadge();
    setEditStatus('1つ前の状態に戻しました', 'ok');
}

// 保存済みの内容と同じに戻ったら「未保存の変更」から外す
function syncPendingWithBaseline(key, state) {
    const base = editBaseline[key] || { assignment: '', visit_slot: null };
    if ((state.assignment || '') === (base.assignment || '')
        && (state.visit_slot || null) === (base.visit_slot || null)) {
        delete pendingEdits[key];
    } else {
        pendingEdits[key] = { assignment: state.assignment || '', visit_slot: state.visit_slot || null };
    }
}

/**
 * マスタで足したシフトの表示名を取り込む。
 *   cook_labels … 調理シフト種類（既存①〜⑤は上書きしない）
 *   care_labels … 勤務時間マスタ（介護看護の「何時〜何時」）。
 *                 時刻を直したらその場で反映したいので、こちらは毎回上書きする。
 */
function registerCustomLabels(data) {
    if (!data) return;
    if (data.cook_labels) {
        const cookBadges = ['badge-cook-1', 'badge-cook-2', 'badge-cook-3', 'badge-cook-4'];
        let bi = 0;
        for (const code of Object.keys(data.cook_labels)) {
            if (data.cook_labels[code] && !ASSIGNMENT_MAP[code]) {
                ASSIGNMENT_MAP[code] = { label: data.cook_labels[code], badgeClass: cookBadges[bi % 4] };
                bi++;
            }
        }
    }
    // 勤務時間マスタの札を人数集計（デイ午前/午後・訪問午前/午後）へ入れ直す。
    //   ユーザー依頼 2026-11: デイ応援・カイテクの札もデイの人数に数える。
    //   名前に「訪問」が入る札は訪問の人数に数える（判定はサーバー側 counts）。
    if (data.care_counts) {
        for (const code of (window.__careCountCodes || [])) {
            DAY_AM_SET.delete(code); DAY_PM_SET.delete(code);
            VISIT_AM_SET.delete(code); VISIT_PM_SET.delete(code);
        }
        window.__careCountCodes = Object.keys(data.care_counts);
        for (const code of window.__careCountCodes) {
            const c = data.care_counts[code] || {};
            if (c.day_am) DAY_AM_SET.add(code);
            if (c.day_pm) DAY_PM_SET.add(code);
            if (c.visit_am) VISIT_AM_SET.add(code);
            if (c.visit_pm) VISIT_PM_SET.add(code);
        }
    }
    if (data.care_labels) {
        const details = data.care_details || {};
        for (const code of Object.keys(data.care_labels)) {
            if (data.care_labels[code]) {
                ASSIGNMENT_MAP[code] = {
                    // 名前は人が打つのでそのまま埋め込まない（バッジは innerHTML で描く）
                    label: escapeHtml(data.care_labels[code]), badgeClass: 'badge-care-time',
                    // マウスを乗せると中抜け・休憩・実働が出る
                    title: escapeHtml(details[code] || data.care_labels[code]),
                };
            }
        }
    }
}

function renderPalette(data) {
    currentShiftData = data;
    registerCustomLabels(data);
    rebuildEditBaseline(data);
    const pal = data.palette || {};
    // 札が多くて探せない（2026-12-23 依頼）→ 種類ごとに分けてたためる・検索で絞れるようにする
    const build = (cls, items, title, isCook) => {
        const boxes = document.querySelectorAll('.' + cls);
        if (!items || !items.length) { boxes.forEach(box => { box.innerHTML = ''; }); return; }
        const groups = isCook ? [['調理', items]] : paletteGroups(items);
        const chip = it =>
            `<span class="palette-chip badge ${(ASSIGNMENT_MAP[it.code] || {}).badgeClass || 'badge-off'}"`
            + ` draggable="true" data-code="${it.code}" data-search="${escapeHtml((it.label + ' ' + (it.title || '')).toLowerCase())}"`
            + ` style="cursor:grab"`
            + (it.title ? ` title="${escapeHtml(it.title)}"` : '')
            + `>${escapeHtml(it.label)}</span>`;
        const html = `<div class="w-full flex flex-wrap items-center gap-2">`
            + `<span class="text-xs font-bold text-gray-500 mr-1">${title}</span>`
            + `<input type="search" class="palette-search border border-gray-300 rounded px-2 py-1 text-sm" style="width:12rem"`
            + ` placeholder="札をさがす（例 8:30・早番）">`
            + `<span class="palette-chip badge badge-off" draggable="true" data-code="off" data-search="休み"`
            + ` style="cursor:grab;border:1px dashed #9ca3af">休み</span>`
            + `<span class="text-xs text-gray-500">マスを押すと時間を打ち込んで直せます</span>`
            + `</div>`
            + groups.map(([name, list]) =>
                `<details class="palette-group w-full"${(list.length > 8 && groups.length > 1) ? '' : ' open'}>`
                + `<summary class="text-xs font-bold text-gray-600 cursor-pointer">${escapeHtml(name)}（${list.length}）</summary>`
                + `<div class="flex flex-wrap items-center gap-2 mt-1">${list.map(chip).join('')}</div>`
                + `</details>`).join('');
        boxes.forEach(box => { box.innerHTML = html; });
    };
    build('palette-care', pal.care, '介護・看護:', false);
    build('palette-cook', pal.cooking, '調理:', true);
    // 駐車場の札（出勤しているマスへドラッグ。マスの札はゴミ箱で外せる）
    const labels = (data.parking_slots || []).concat(['コイン']);
    const parkingHtml = `<span class="text-xs font-bold text-gray-500 mr-1">駐車場:</span>`
        + labels.map(lb =>
            `<span class="palette-chip badge" draggable="true" data-parking="${escapeHtml(lb)}"`
            + ` title="出勤している人のマスへドラッグすると駐車場を付けられます"`
            + ` style="cursor:grab;background:${lb === 'コイン' ? '#9ca3af' : '#7c3aed'};color:#fff">`
            + `${escapeHtml(parkingText(lb))}</span>`).join('');
    document.querySelectorAll('.palette-parking').forEach(box => { box.innerHTML = parkingHtml; });
    updatePendingBadge();
}

// 介護・看護の札を種類ごとに分ける（デイ／早番・遅番／訪問／看護／足した時間）
function paletteGroups(items) {
    const order = ['デイ', '早番・遅番', '訪問', '看護', '足した時間'];
    const by = {};
    items.forEach(it => {
        const c = it.code || '';
        let g = 'デイ';
        if (c.indexOf('wt_') === 0) g = '足した時間';
        else if (c === 'early' || c === 'late') g = '早番・遅番';
        else if (c.indexOf('visit') !== -1) g = '訪問';
        else if (c === 'nurse_short') g = '看護';
        (by[g] = by[g] || []).push(it);
    });
    return order.filter(g => by[g]).map(g => [g, by[g]]);
}

// 札の検索（打った文字が入っている札だけを残す）
document.addEventListener('input', e => {
    const box = e.target.closest && e.target.closest('.palette-search');
    if (!box) return;
    const root = box.closest('.palette-care, .palette-cook');
    if (!root) return;
    const q = box.value.trim().toLowerCase().replace(/：/g, ':');
    root.querySelectorAll('.palette-group').forEach(g => {
        let hit = 0;
        g.querySelectorAll('.palette-chip').forEach(c => {
            const ok = !q || (c.dataset.search || '').indexOf(q) !== -1;
            c.style.display = ok ? '' : 'none';
            if (ok) hit++;
        });
        g.style.display = hit ? '' : 'none';
        if (q && hit) g.open = true;
    });
});

function setEditStatus(msg, kind) {
    const els = document.querySelectorAll('.edit-status');
    if (!els.length) return;
    els.forEach(el => {
        el.textContent = msg || '';
        el.className = 'edit-status text-sm font-bold ' + (
            kind === 'error' ? 'text-red-600' : kind === 'ok' ? 'text-emerald-700' : 'text-gray-600'
        );
    });
    if (msg && kind === 'ok') {
        clearTimeout(window.__editStatusTimer);
        window.__editStatusTimer = setTimeout(
            () => { document.querySelectorAll('.edit-status').forEach(el => { el.textContent = ''; }); },
            6000);
    }
}

function updatePendingBadge() {
    const n = Object.keys(pendingEdits).length + Object.keys(pendingParking).length
        + Object.keys(pendingBreaks).length;
    document.querySelectorAll('.pending-count').forEach(badge => {
        badge.textContent = n ? `未保存の変更 ${n}件` : '';
    });
    // 押せない（白い）ボタンで迷わないよう、いつでも押せるようにしておく
    document.querySelectorAll('.save-edits-btn').forEach(btn => {
        btn.disabled = false;
        btn.textContent = n ? `変更を保存（${n}件）` : '変更を保存';
    });
    document.querySelectorAll('.undo-edit-btn').forEach(b => {
        b.disabled = editUndoStack.length === 0;
    });
}

function applyLocalEdit(dateStr, staffId, code) {
    if (!currentShiftData) return;
    recordUndo(dateStr, staffId);
    const shifts = currentShiftData.shifts || [];
    const idx = shifts.findIndex(x => x.date === dateStr && x.staff_id === staffId);
    if (code === '' || code === 'off' || code === 'cook_off') {
        if (idx >= 0) shifts.splice(idx, 1);
    } else if (idx >= 0) {
        shifts[idx] = Object.assign({}, shifts[idx], {
            assignment: code, bath_role: null, break_start: null, counselor_desk_slots: null,
        });
    } else {
        shifts.push({ date: dateStr, staff_id: staffId, assignment: code });
    }
    syncPendingWithBaseline(editKey(dateStr, staffId), cellStateOf(dateStr, staffId));
    afterLocalEdit();
}

// 訪問へ出る時間帯だけを変える（シフト本体はそのまま）
function applyLocalVisitSlot(dateStr, staffId, slot) {
    if (!currentShiftData) return;
    recordUndo(dateStr, staffId);
    const shifts = currentShiftData.shifts || [];
    const idx = shifts.findIndex(x => x.date === dateStr && x.staff_id === staffId);
    if (idx >= 0) {
        shifts[idx] = Object.assign({}, shifts[idx], { visit_slot: slot });
    } else if (slot && slot !== 'none') {
        // 休みの人に訪問だけを割り当てる
        shifts.push({
            date: dateStr, staff_id: staffId,
            assignment: slot === 'am' ? 'visit_am' : 'visit_pm', visit_slot: slot,
        });
    }
    syncPendingWithBaseline(editKey(dateStr, staffId), cellStateOf(dateStr, staffId));
    afterLocalEdit();
}

function afterLocalEdit() {
    renderCalendar(currentShiftData, currentYear, currentMonth);
    checkPublicHolidayLocally();
    updatePendingBadge();
}

// 公休（休みの日数）が目標とずれていたら、その場で警告として出す
function checkPublicHolidayLocally() {
    if (!currentShiftData) return;
    const days = new Date(currentYear, currentMonth, 0).getDate();
    const work = {};
    (currentShiftData.shifts || []).forEach(x => {
        if (x.assignment && x.assignment !== 'off' && x.assignment !== 'cook_off') {
            work[x.staff_id] = (work[x.staff_id] || 0) + 1;
        }
    });
    const extra = [];
    (currentShiftData.staff_list || []).forEach(s => {
        const target = s.public_holiday_target || 0;
        if (!target) return;
        // パート等の自動算出の目標は目安なので警告は出さない（サーバー側と同じ扱い）
        if (s.public_holiday_warn === false) return;
        // 休み希望・固定休で必ず休みになる日数のほうが多い月は、そちらが実効目標
        //   （設定15日・希望休17日で「差+7日」と出しても直しようがないため）
        const minOff = s.public_holiday_min_off || 0;
        const eff = Math.max(target, minOff);
        const off = days - (work[s.id] || 0);
        if (off !== eff) {
            const diff = off - eff;
            const sign = diff > 0 ? '+' : '';
            const head = eff > target
                ? `公休日数: ${s.name} 目標${eff}日（設定${target}日／休み希望・固定休で今月は最低${eff}日）`
                : `公休日数: ${s.name} 目標${target}日`;
            extra.push({
                date: `${currentYear}-${String(currentMonth).padStart(2, '0')}-01`,
                warning_type: 'public_holiday_unmet',
                message: `${head} / 実際${off}日（差${sign}${diff}日）`,
            });
        }
    });
    const base = (currentShiftData.warnings || []).filter(w => w.warning_type !== 'public_holiday_unmet');
    renderWarnings(base.concat(extra));
}

function discardShiftEdits() {
    if (!Object.keys(pendingEdits).length && !Object.keys(pendingParking).length
        && !Object.keys(pendingBreaks).length) {
        setEditStatus('取り消す変更はありません'); return;
    }
    pendingEdits = {};
    pendingParking = {};
    pendingBreaks = {};
    editUndoStack = [];
    setEditStatus('変更をすべて取り消しました（保存済みの内容に戻しました）', 'ok');
    loadShifts(currentYear, currentMonth);
}

function saveShiftEdits() {
    if (!Object.keys(pendingEdits).length && !Object.keys(pendingParking).length
        && !Object.keys(pendingBreaks).length) {
        setEditStatus('変更はありません（表のマスをドラッグすると変えられます）', 'error');
        return;
    }
    const parking = Object.entries(pendingParking).map(([k, label]) => {
        const parts = k.split('|');
        return { date: parts[0], staff_id: Number(parts[1]), label: label };
    });
    const changes = Object.entries(pendingEdits).map(([k, v]) => {
        const parts = k.split('|');
        const ch = { date: parts[0], staff_id: Number(parts[1]) };
        if (v.assignment !== undefined) ch.assignment = v.assignment;
        if (v.visit_slot !== undefined) ch.visit_slot = v.visit_slot;
        return ch;
    });
    // 休憩の時刻だけの変更は、勤務の変更のあとに送る（勤務を変えると休憩がふつうの時刻に戻るため）
    Object.entries(pendingBreaks).forEach(([k, b]) => {
        const parts = k.split('|');
        changes.push({ date: parts[0], staff_id: Number(parts[1]), break_start: b });
    });
    if (!changes.length && !parking.length) return;
    const btns = document.querySelectorAll('.save-edits-btn');
    btns.forEach(b => { b.disabled = true; b.textContent = '保存中...'; });
    fetchWithCsrf('/api/shift/cells', {
        method: 'POST',
        body: JSON.stringify({ year: currentYear, month: currentMonth,
                               changes: changes, parking: parking }),
    })
        .then(r => r.json().then(j => ({ ok: r.ok, j: j })))
        .then(res => {
            if (!res.ok) throw new Error(res.j.error || '保存に失敗しました');
            pendingEdits = {};
            pendingParking = {};
            pendingBreaks = {};
            editUndoStack = [];
            setEditStatus(`保存しました（${res.j.applied}件）`, 'ok');
            loadShifts(currentYear, currentMonth);
        })
        .catch(e => setEditStatus('保存に失敗しました: ' + e.message, 'error'))
        .finally(() => {
            btns.forEach(b => { b.disabled = false; });
            updatePendingBadge();
        });
}

// ドラッグ&ドロップ（表とパレットにイベント委譲で1度だけ登録）
/* --- 役員・事務の予定（クリックで選ぶ） --- */
let execTarget = null;   // {date, staffId}

const PLAN_ONLY_CATEGORIES = ['executive', 'office'];
const EXEC_NO_TIME_KINDS = ['終日休み', '終日デイ'];
// 区分ごとに選べる内容（事務は面接・契約を出さない）
const PLAN_KINDS = {
    executive: ['終日休み', '終日デイ', '在宅勤務', '本部勤務', 'デイ', 'デイ面接', '契約'],
    office:    ['終日休み', '終日デイ', '在宅勤務', '本部勤務', 'デイ'],
};

function isPlanOnlyStaff(staff) {
    return PLAN_ONLY_CATEGORIES.indexOf(staff && staff.job_category) !== -1;
}

function planCategoryOf(staffId) {
    const s = ((currentShiftData || {}).staff_list || []).find(x => x.id === staffId);
    return (s && s.job_category) === 'office' ? 'office' : 'executive';
}

function execTimeOptions() {
    const opts = ['<option value="">指定なし</option>'];
    for (let h = 6; h <= 21; h++) {
        for (const m of ['00', '30']) {
            const t = `${h}:${m}`;
            opts.push(`<option value="${t}">${t}</option>`);
        }
    }
    return opts.join('');
}

function openExecModal(dateStr, staffId, current) {
    execTarget = { date: dateStr, staffId: staffId };
    const modal = document.getElementById('exec-modal');
    if (!modal) return;
    const start = document.getElementById('exec-start');
    const end = document.getElementById('exec-end');
    if (!start.options.length) { start.innerHTML = execTimeOptions(); end.innerHTML = execTimeOptions(); }

    // いま入っている内容を初期値にする（例: "exec:9:00-12:00 デイ面接"）
    let kind = '終日休み', from = '', to = '';
    if (current === 'exec_off') {
        kind = '終日休み';
    } else if (current && current.indexOf('exec:') === 0) {
        const text = current.slice(5);
        const m = text.match(/^(\d{1,2}:\d{2})-(\d{1,2}:\d{2})\s*(.*)$/);
        if (m) { from = m[1]; to = m[2]; kind = m[3] || 'デイ'; }
        else { kind = text; }
    }
    const sel = document.getElementById('exec-kind');
    const kinds = PLAN_KINDS[planCategoryOf(staffId)] || PLAN_KINDS.executive;
    sel.innerHTML = kinds.map(k => `<option value="${k}">${k}</option>`).join('')
        + '<option value="その他">その他（自分で入力）</option>';
    const known = Array.from(sel.options).some(o => o.value === kind);
    sel.value = known ? kind : 'その他';
    document.getElementById('exec-free').value = known ? '' : kind;
    start.value = from;
    end.value = to;
    document.getElementById('exec-modal-when').textContent = dateStr.replace(/^\d+-/, '').replace('-', '/');
    onExecKindChange();
    modal.classList.remove('hidden');
}

function onExecKindChange() {
    const kind = document.getElementById('exec-kind').value;
    const freeRow = document.getElementById('exec-free-row');
    const timeRow = document.getElementById('exec-time-row');
    freeRow.classList.toggle('hidden', kind !== 'その他');
    timeRow.classList.toggle('hidden', EXEC_NO_TIME_KINDS.indexOf(kind) !== -1);
}

function closeExecModal() {
    const modal = document.getElementById('exec-modal');
    if (modal) modal.classList.add('hidden');
    execTarget = null;
}

function applyExecPlan() {
    if (!execTarget) return;
    let kind = document.getElementById('exec-kind').value;
    if (kind === 'その他') {
        kind = (document.getElementById('exec-free').value || '').trim();
        if (!kind) { setEditStatus('内容を入力してください', 'error'); return; }
    }
    let code;
    if (kind === '終日休み') {
        code = 'exec_off';
    } else {
        const from = document.getElementById('exec-start').value;
        const to = document.getElementById('exec-end').value;
        const withTime = (EXEC_NO_TIME_KINDS.indexOf(kind) === -1) && from && to;
        code = 'exec:' + (withTime ? `${from}-${to} ${kind}` : kind);
    }
    applyLocalEdit(execTarget.date, execTarget.staffId, code.slice(0, 30));
    setEditStatus('予定を入れました（保存を押すと確定します）', 'ok');
    closeExecModal();
}

function clearExecPlan() {
    if (!execTarget) return;
    applyLocalEdit(execTarget.date, execTarget.staffId, '');
    setEditStatus('予定を消しました', 'ok');
    closeExecModal();
}

// 表を横に動かすスライダー（表の上と、介護看護と調理の間）。
//   ブラウザ標準のスクロールバーは環境によって自動で隠れてしまうため、
//   いつでも見える自前のスライダーを描いて本体と連動させる。
function tableSliders() {
    return Array.from(document.querySelectorAll('.proxy-slider'));
}

function updateTableSliders() {
    const main = document.getElementById('table-scroll');
    if (!main) return;
    const max = Math.max(1, main.scrollWidth - main.clientWidth);
    tableSliders().forEach(sl => {
        sl.style.width = main.clientWidth + 'px';
        const thumb = sl.querySelector('.slider-thumb');
        if (!thumb) return;
        const track = sl.clientWidth;
        const w = Math.max(48, Math.round(track * (main.clientWidth / main.scrollWidth)));
        thumb.style.width = w + 'px';
        thumb.style.left = Math.round((main.scrollLeft / max) * (track - w)) + 'px';
    });
}

function syncTableScrollbars() {
    const main = document.getElementById('table-scroll');
    const table = document.getElementById('calendar-table');
    if (!main || !table) return;

    tableSliders().forEach(sl => {
        if (sl.dataset.sliderReady === '1') return;
        sl.dataset.sliderReady = '1';
        const jumpTo = clientX => {
            const rect = sl.getBoundingClientRect();
            const thumb = sl.querySelector('.slider-thumb');
            const w = thumb ? thumb.offsetWidth : 48;
            const x = Math.min(Math.max(clientX - rect.left - w / 2, 0), rect.width - w);
            const max = Math.max(1, main.scrollWidth - main.clientWidth);
            main.scrollLeft = (x / Math.max(1, rect.width - w)) * max;
        };
        sl.addEventListener('pointerdown', e => {
            sl.setPointerCapture(e.pointerId);
            sl.dataset.dragging = '1';
            jumpTo(e.clientX);
            e.preventDefault();
        });
        sl.addEventListener('pointermove', e => {
            if (sl.dataset.dragging === '1') jumpTo(e.clientX);
        });
        ['pointerup', 'pointercancel'].forEach(ev =>
            sl.addEventListener(ev, () => { sl.dataset.dragging = ''; }));
    });

    if (main.dataset.sliderReady !== '1') {
        main.dataset.sliderReady = '1';
        main.addEventListener('scroll', updateTableSliders);
        window.addEventListener('resize', updateTableSliders);
    }
    updateTableSliders();
}

function initShiftDragAndDrop() {
    const table = document.getElementById('calendar-table');
    if (!table || table.dataset.dndReady === '1') return;
    table.dataset.dndReady = '1';

    document.querySelectorAll('.trash-box').forEach(trash => {
        if (trash.dataset.dndReady === '1') return;
        trash.dataset.dndReady = '1';
        trash.addEventListener('dragover', e => {
            if (!window.__dragInfo || window.__dragInfo.type === 'palette'
                || window.__dragInfo.type === 'parking') return;
            e.preventDefault();
            trash.style.background = '#fee2e2';
            trash.style.borderColor = '#ef4444';
            trash.style.color = '#b91c1c';
        });
        trash.addEventListener('dragleave', () => {
            trash.style.background = '';
            trash.style.borderColor = '';
            trash.style.color = '';
        });
        trash.addEventListener('drop', e => {
            const info = window.__dragInfo;
            trash.style.background = '';
            trash.style.borderColor = '';
            trash.style.color = '';
            if (!info || info.type === 'palette' || info.type === 'parking') {
                window.__dragInfo = null; return;
            }
            e.preventDefault();
            if (info.type === 'parkingCell') {
                applyLocalParking(info.date, info.staffId, '');
                setEditStatus('駐車場を外しました（保存を押すと確定します）', 'ok');
            } else if (info.type === 'visit') {
                // 早番に自動で付いている訪問も「行かない」にして消す
                applyLocalVisitSlot(info.date, info.staffId, info.explicit ? null : 'none');
                setEditStatus('訪問を消しました', 'ok');
            } else {
                applyLocalEdit(info.date, info.staffId, '');
                setEditStatus('シフトを消しました（休みになります）', 'ok');
            }
            window.__dragInfo = null;
        });
    });

    document.querySelectorAll('.edit-bar').forEach(bar => {
        if (bar.dataset.dndReady === '1') return;
        bar.dataset.dndReady = '1';
        bar.addEventListener('dragstart', e => {
            const chip = e.target.closest('.palette-chip');
            if (!chip) return;
            if (chip.dataset.parking) {
                window.__dragInfo = { type: 'parking', label: chip.dataset.parking };
                e.dataTransfer.effectAllowed = 'copy';
                e.dataTransfer.setData('text/plain', chip.dataset.parking);
                return;
            }
            window.__dragInfo = { type: 'palette', code: chip.dataset.code };
            e.dataTransfer.effectAllowed = 'copy';
            e.dataTransfer.setData('text/plain', chip.dataset.code);
        });
    });

    table.addEventListener('dragstart', e => {
        const pchip = e.target.closest('.parking-chip');
        if (pchip) {
            // 駐車場の札だけを別のマスへ移す／ゴミ箱で外す
            window.__dragInfo = {
                type: 'parkingCell', label: pchip.dataset.label,
                date: pchip.dataset.date, staffId: Number(pchip.dataset.staff),
            };
            e.dataTransfer.effectAllowed = 'move';
            e.dataTransfer.setData('text/plain', pchip.dataset.label);
            e.stopPropagation();
            return;
        }
        const chip = e.target.closest('.visit-chip');
        if (chip) {
            // 「訪問（午前/午後）」の札だけを切り離して別の職員へ渡す
            const cellTd = chip.closest('td.shift-cell');
            window.__dragInfo = {
                type: 'visit', code: 'visit_am', slot: chip.dataset.slot || 'am',
                date: chip.dataset.date, staffId: Number(chip.dataset.staff), group: 'care',
                explicit: !!(currentShiftData && (currentShiftData.shifts || []).some(
                    x => x.date === chip.dataset.date
                      && x.staff_id === Number(chip.dataset.staff) && x.visit_slot)),
            };
            e.dataTransfer.effectAllowed = 'move';
            e.dataTransfer.setData('text/plain', 'visit_am');
            e.stopPropagation();
            return;
        }
        const td = e.target.closest('td.shift-cell');
        if (!td || !td.dataset.assignment) return;
        window.__dragInfo = {
            type: 'cell', code: td.dataset.assignment, date: td.dataset.date,
            staffId: Number(td.dataset.staff), group: td.dataset.group,
        };
        e.dataTransfer.effectAllowed = 'move';
        e.dataTransfer.setData('text/plain', td.dataset.assignment);
    });
    table.addEventListener('dragover', e => {
        const td = e.target.closest('td.shift-cell');
        if (!td || !window.__dragInfo) return;
        e.preventDefault();
        td.style.outline = '2px dashed #10b981';
    });
    table.addEventListener('dragleave', e => {
        const td = e.target.closest('td.shift-cell');
        if (td) td.style.outline = '';
    });
    table.addEventListener('drop', e => {
        const td = e.target.closest('td.shift-cell');
        const info = window.__dragInfo;
        if (!td || !info) return;
        e.preventDefault();
        td.style.outline = '';
        const toDate = td.dataset.date;
        const toStaff = Number(td.dataset.staff);
        const toGroup = td.dataset.group;
        const code = info.code;
        if (info.type === 'parking' || info.type === 'parkingCell') {
            window.__dragInfo = null;
            const nowA = td.dataset.assignment || '';
            if (!nowA || nowA === 'off' || nowA === 'cook_off' || nowA === 'exec_off') {
                setEditStatus('駐車場は出勤しているマスにだけ付けられます', 'error');
                return;
            }
            if (info.type === 'parkingCell' && info.date === toDate && info.staffId === toStaff) return;
            beginEditGroup(() => {
                if (info.type === 'parkingCell') applyLocalParking(info.date, info.staffId, '');
                applyLocalParking(toDate, toStaff, info.label);
            });
            // 同じ日に同じ番号の人がほかにいたら知らせる（コインは何人でも可）
            const sameDay = (currentShiftData.parking || {})[toDate] || {};
            const dup = info.label !== 'コイン' && Object.entries(sameDay).some(
                ([sid, lb]) => Number(sid) !== toStaff && lb === info.label);
            setEditStatus(dup
                ? `${parkingText(info.label)}は同じ日にほかの人にも付いています`
                : `${parkingText(info.label)}を付けました（保存を押すと確定します）`,
                dup ? 'error' : 'ok');
            return;
        }
        if (toGroup === 'plan') {
            setEditStatus('役員・事務は予定だけです。セルをクリックで選んでください', 'error');
            window.__dragInfo = null;
            return;
        }
        // 訪問NG（訪問可がオフ）の職員には訪問を入れられない
        const VISIT_CODES = ['visit_am', 'visit_pm', 'visit_am_day_p4', 'day_p3_visit_pm', 'visit_full'];
        if (info.type === 'visit' || VISIT_CODES.indexOf(code) !== -1) {
            const toStaffInfo = ((currentShiftData || {}).staff_list || [])
                .find(x => x.id === toStaff);
            if (toStaffInfo && toStaffInfo.can_visit === false) {
                setEditStatus(`${toStaffInfo.name}さんは訪問NGの設定です（職員設定で「訪問可」をONにしてください）`, 'error');
                window.__dragInfo = null;
                return;
            }
        }
        const isCookCode = code.indexOf('cooking_') === 0 || code === 'cook_off';
        if (code !== 'off' && isCookCode !== (toGroup === 'cooking')) {
            setEditStatus('介護・看護と調理のシフトは入れ替えられません', 'error');
            window.__dragInfo = null;
            return;
        }
        if (info.type === 'visit') {
            if (toGroup === 'cooking') {
                setEditStatus('訪問は介護・看護の職員にだけ割り当てられます', 'error');
                window.__dragInfo = null;
                return;
            }
            if (info.date === toDate && info.staffId === toStaff) {
                window.__dragInfo = null;
                return;
            }
            const slot = info.slot || 'am';
            beginEditGroup(() => {
                // 元の人が明示の訪問担当だったら外す（早番の暗黙分は表示だけ）
                if (info.explicit) applyLocalVisitSlot(info.date, info.staffId, null);
                // 相手はいまのシフトのまま「訪問（午前/午後）」を付ける
                applyLocalVisitSlot(toDate, toStaff, slot);
            });
            setEditStatus(
                slot === 'am' ? '午前訪問を移しました（シフトはそのままで訪問（午前）が付きます）'
                              : '午後訪問を移しました', 'ok');
            window.__dragInfo = null;
            return;
        }
        if (info.type === 'cell') {
            if (info.date === toDate && info.staffId === toStaff) {
                window.__dragInfo = null;
                return;
            }
            beginEditGroup(() => {
                applyLocalEdit(info.date, info.staffId, '');   // 移動元は休みにする
                applyLocalEdit(toDate, toStaff, code === 'off' ? '' : code);
            });
            if (info.date !== toDate) setEditStatus('別の日へ移しました', 'ok');
            window.__dragInfo = null;
            return;
        }
        const nowCode = td.dataset.assignment || '';
        if ((code === 'visit_am' || code === 'visit_pm')
            && nowCode && nowCode !== 'off'
            && nowCode !== 'visit_am' && nowCode !== 'visit_pm') {
            // いまのシフトはそのままで、下に「訪問（午前/午後）」を付ける
            applyLocalVisitSlot(toDate, toStaff, code === 'visit_am' ? 'am' : 'pm');
            setEditStatus(code === 'visit_am'
                ? 'いまのシフトの下に「訪問（午前）」を付けました'
                : 'いまのシフトの下に「訪問（午後）」を付けました', 'ok');
            window.__dragInfo = null;
            return;
        }
        applyLocalEdit(toDate, toStaff, code === 'off' ? '' : code);
        window.__dragInfo = null;
    });

    // 役員: セルをクリックすると予定を選ぶ画面が出る
    table.addEventListener('click', e => {
        const td = e.target.closest('td.shift-cell');
        if (!td) return;
        if (td.dataset.group === 'plan') {
            openExecModal(td.dataset.date, Number(td.dataset.staff), td.dataset.assignment || '');
            return;
        }
        // 駐車場・訪問の札を押したときは開かない（ドラッグ用）
        if (e.target.closest('.parking-chip, .visit-chip')) return;
        // 手直しのバーが出ている（編集できる）ときだけ開く
        if (!document.querySelector('.edit-bar:not(.hidden)')) return;
        if (td.dataset.group === 'care' || td.dataset.group === 'cooking') {
            openCellEditor(td.dataset.date, Number(td.dataset.staff), td.dataset.group);
        }
    });

    // オンコール担当の入れ替え（プルダウン）
    table.addEventListener('change', e => {
        const sel = e.target.closest('.oncall-select');
        if (!sel) return;
        const value = sel.value ? Number(sel.value) : null;
        fetchWithCsrf('/api/oncall', {
            method: 'POST',
            body: JSON.stringify({ date: sel.dataset.date, staff_id: value }),
        })
            .then(r => r.json().then(j => ({ ok: r.ok, j: j })))
            .then(res => {
                if (!res.ok) throw new Error(res.j.error || '変更に失敗しました');
                if (currentShiftData) {
                    currentShiftData.oncall = currentShiftData.oncall || {};
                    currentShiftData.oncall[res.j.date] = res.j.name || '';
                }
                setEditStatus(
                    `オンコールを変更しました（${res.j.date}: ${res.j.name || '未割当'}）`
                    + '　※オンコールは選んだ時点で保存されます', 'ok');
                // 変えたところが分かるように、その場を少し光らせる
                sel.style.outline = '2px solid #10b981';
                sel.style.background = '#ecfdf5';
                setTimeout(() => { sel.style.outline = ''; sel.style.background = ''; }, 1600);
            })
            .catch(err => {
                setEditStatus('オンコールの変更に失敗しました: ' + err.message, 'error');
                loadShifts(currentYear, currentMonth);
            });
    });
}

function renderCalendar(data, year, month) {
    const table = document.getElementById('calendar-table');
    if (!table) return;
    currentShiftData = data;

    registerCustomLabels(data);

    const shifts = data.shifts || [];
    const staffList = data.staff_list || [];
    const fixedSet = new Set(data.fixed_staff_ids || []);  // 依頼文28: 固定中の職員ID
    const holidays = data.holidays || {};
    const oncallMap = data.oncall || {};  // {date: 氏名} オンコール担当
    const dayOffMap = data.day_off_requests || {};  // {date: [staff_id,...]} 休み希望
    const parkingMap = data.parking || {};  // 駐車場 {date: {staff_id: "4"/"7"/"8"/"コイン"}}
    // 手入力のスケジュール {date: {staff_id: [{label}, ...]}}（ユーザー依頼 2026-08）
    const planMap = data.plans || {};
    const PLAN_PLACEHOLDER = '<span style="color:#d1d5db;font-size:10px">＋</span>';

    // その日の手入力スケジュールを小さく並べる（勤務の下に付ける）
    function planLines(dateStr, staffId) {
        const list = (planMap[dateStr] || {})[String(staffId)] || [];
        return list.map(pl =>
            `<div style="font-size:9px;font-weight:700;color:#047857">${escapeHtml(pl.label)}</div>`
        ).join('');
    }

    // 駐車場バッジ（車通勤・出勤者のみ map に存在）
    function parkingBadge(dateStr, staffId) {
        const byStaff = parkingMap[dateStr];
        const label = byStaff && byStaff[staffId];
        if (!label) return '';
        // ドラッグで別のマスへ移す／ゴミ箱で外せる（手直し）
        const attrs = ` draggable="true" data-date="${dateStr}" data-staff="${staffId}"`
            + ` data-label="${escapeHtml(label)}" title="ドラッグで移動、ゴミ箱で外せます"`;
        if (label === 'コイン') {
            return ` <span class="badge parking-chip"${attrs} style="background:#9ca3af;color:#fff;cursor:grab">コイン</span>`;
        }
        return ` <span class="badge parking-chip"${attrs} style="background:#7c3aed;color:#fff;cursor:grab">P${escapeHtml(label)}</span>`;
    }

    const careStaff = staffList.filter(s => s.department !== 'cooking');
    const cookingStaff = staffList.filter(s => s.department === 'cooking');
    const hasCooking = cookingStaff.length > 0;

    // ② 看護師/PTのIDセット（デイ人数カウントから除外）
    const nursePtIds = new Set();
    careStaff.forEach(s => {
        if (isNurseOrPtStaff(s)) {
            nursePtIds.add(s.id);
        }
    });

    const shiftMap = {};
    const phoneDutyMap = {};
    const deskSlotMap = {};  // ③ {date: {staff_id: [slot_idx, ...]}}
    const bathMap = {};      // お風呂当番 {date: {staff_id: "中"/"外"}}
    const mealMap = {};      // 食事介助 {date: {staff_id: "12:00-13:00"}}
    const breakMap = {};     // 休憩の目安 {date: {staff_id: "12:30"}}（2026-11-24 依頼）
    const visitMap = {};     // 訪問へ出る時間帯 {date: {staff_id: "am"/"pm"}}
    shifts.forEach(s => {
        if (!shiftMap[s.date]) shiftMap[s.date] = {};
        shiftMap[s.date][s.staff_id] = s.assignment;
        if (s.visit_slot) {
            if (!visitMap[s.date]) visitMap[s.date] = {};
            visitMap[s.date][s.staff_id] = s.visit_slot;
        }
        if (s.is_phone_duty) {
            if (!phoneDutyMap[s.date]) phoneDutyMap[s.date] = {};
            phoneDutyMap[s.date][s.staff_id] = true;
        }
        if (s.counselor_desk_slots && s.counselor_desk_slots.length > 0) {
            if (!deskSlotMap[s.date]) deskSlotMap[s.date] = {};
            deskSlotMap[s.date][s.staff_id] = s.counselor_desk_slots;
        }
        if (s.bath_role) {
            if (!bathMap[s.date]) bathMap[s.date] = {};
            bathMap[s.date][s.staff_id] = s.bath_role;
        }
        if (s.meal_assist) {
            if (!mealMap[s.date]) mealMap[s.date] = {};
            mealMap[s.date][s.staff_id] = s.meal_assist;
        }
        if (s.break_start && !String(s.assignment || '').startsWith('cooking')) {
            if (!breakMap[s.date]) breakMap[s.date] = {};
            breakMap[s.date][s.staff_id] = s.break_start;
        }
    });

    const daysInMonth = new Date(year, month, 0).getDate();

    // --- 階別の デイ利用日／訪問日（曜日ルール）---
    //   2階・3階・外部デイそれぞれの曜日は設定画面が正。API の operating_days から受け取る。
    //   API が未対応の場合は従来どおりの曜日にフォールバックする。
    //   設定側は 0=月〜6=日、JS の getDay() は 0=日〜6=土 なので添字を揃えて保持する。
    const _opDays = data.operating_days || {};
    function toGetDaySet(list, fallback) {
        // 未設定(undefined)なら既定値。空配列は「その曜日は無し」の明示指定として尊重する。
        const src = Array.isArray(list) ? list : fallback;
        // 0=月..6=日 → getDay() の 0=日..6=土 へ変換
        return new Set(src.map(d => (d + 1) % 7));
    }
    const F3_DAY = toGetDaySet(_opDays.floor3_day_service, [1, 4, 6]); // 既定 火金日
    const F3_VISIT = toGetDaySet(_opDays.floor3_visit, [0, 3]);        // 既定 月木
    const F2_DAY = toGetDaySet(_opDays.floor2_day_service, [0, 3, 5]); // 既定 月木土
    const F2_VISIT = toGetDaySet(_opDays.floor2_visit, [1, 4]);        // 既定 火金
    const EXT_DAY = toGetDaySet(_opDays.external_day_service, [2]);    // 既定 水
    // 3階=黄・2階=橙・外部デイ=灰、訪問は青文字
    function badge(text, bg) {
        return `<span style="display:inline-block;background:${bg};color:#333;`
             + `font-size:8px;line-height:1.3;padding:0 2px;border-radius:2px">${text}</span>`;
    }
    function visitBadge(text) {
        return `<span style="display:inline-block;color:#1d4ed8;font-weight:700;`
             + `font-size:8px;line-height:1.3;margin-left:1px">${text}</span>`;
    }
    function floorAnnotHtml(dow) {
        let s = '';
        if (F3_DAY.has(dow)) s += badge('デイ3階', '#FDE047');
        if (F2_DAY.has(dow)) s += badge('デイ2階', '#FDBA74');
        if (EXT_DAY.has(dow)) s += badge('外部デイ', '#CBD5E1');
        if (F3_VISIT.has(dow)) s += visitBadge('訪3階');
        if (F2_VISIT.has(dow)) s += visitBadge('訪2階');
        return s ? `<br>${s}` : '';
    }

    // 各日付（列）のメタ情報を事前計算（縦＝職員名・横＝日付）
    const dayMeta = [];
    for (let day = 1; day <= daysInMonth; day++) {
        const dateStr = `${year}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
        const dayOfWeek = new Date(year, month - 1, day).getDay();
        let colClass = '';
        if (holidays[dateStr]) {
            colClass = 'row-holiday';
        } else if (dayOfWeek === 6) {
            colClass = 'row-saturday';
        } else if (dayOfWeek === 0) {
            colClass = 'row-sunday';
        }
        const holidayName = holidays[dateStr]
            ? `<br><span style="font-size:9px;font-weight:normal;color:#b45309">${escapeHtml(holidays[dateStr])}</span>` : '';
        dayMeta.push({
            dateStr,
            colClass,
            isVisitDay: F3_VISIT.has(dayOfWeek) || F2_VISIT.has(dayOfWeek),
            label: `${month}/${day}<br>${DAY_NAMES[dayOfWeek]}${holidayName}${floorAnnotHtml(dayOfWeek)}`,
        });
    }

    const totalCols = daysInMonth + 2;   // 職員名 + 日付 + 出勤日数

    // ヘッダー行（日付が横並び）
    function headerRowHtml() {
        let h = '<tr>';
        h += '<th class="date-cell" style="text-align:left;min-width:120px;left:0;position:sticky;z-index:11">職員名</th>';
        dayMeta.forEach(m => {
            h += `<th class="date-cell ${m.colClass}" style="min-width:62px">${m.label}</th>`;
        });
        h += '<th class="date-cell">出勤<br>日数</th>';
        h += '</tr>';
        return h;
    }

    // セクション見出し行
    function sectionTitleRow(title) {
        return `<tr><td colspan="${totalCols}" style="background:#1f2937;color:#fff;font-weight:700;text-align:left;padding:6px 10px">${title}</td></tr>`;
    }

    // その日に「午前訪問」を明示的に割り当てられた職員がいるか
    function hasExplicitAmVisit(dateStr) {
        const day = shiftMap[dateStr] || {};
        if (Object.values(day).some(a => VISIT_AM_SET.has(a))) return true;
        const vs = visitMap[dateStr] || {};
        return Object.values(vs).some(v => v === 'am');
    }

    // その日付が訪問の営業日か（2階・3階いずれかが訪問の曜日）
    function isVisitDate(dateStr) {
        const parts = String(dateStr).split('-').map(Number);
        if (parts.length !== 3) return false;
        const dow = new Date(parts[0], parts[1] - 1, parts[2]).getDay();
        return F3_VISIT.has(dow) || F2_VISIT.has(dow);
    }

    // 休みのセル。本人が休み希望を出していた日は「希望休」と分かるようにする。
    function offCellHtml(dateStr, s) {
        const ids = dayOffMap[dateStr] || [];
        if (ids.indexOf(s.id) !== -1) {
            return '<span class="badge" style="background:#fde68a;color:#92400e">希望休</span>';
        }
        return '<span class="badge badge-off">休</span>';
    }

    // ケアスタッフ 1 セルの中身（勤務＋手入力のスケジュール）
    function careCellHtml(dateStr, s) {
        const plans = planLines(dateStr, s.id);
        const base = careShiftCellHtml(dateStr, s);
        // 予定だけ入っている役員・事務のセルは「＋」を出さない
        return ((plans && base === PLAN_PLACEHOLDER) ? '' : base) + plans;
    }

    /* 勤務表示を職種の名前に差し替える（ユーザー依頼 2026-09）。
         「内田さんはドライバーのみで水曜日ドライバーとしてでます」
         「大山さんも看護ってだして　介護職員のカウントではなく看護師です」
       デイの札のままだと何の仕事か分からないので、マスを
       「ドライバー8:30-17:30」「看護9:00-16:00」と出す。
       デイの2文字だけ差し替えて時刻や「午前のみ」は残す。
       ※人数カウントは別（看護師・ドライバーはもともと介護の配置人数に数えない）。 */
    function roleDisplayName(staff) {
        if (!staff) return '';
        if (staff.job_category === 'driver') return 'ドライバー';
        const codes = staff.qualification_codes || [];
        const names = staff.qualifications || [];
        if (codes.indexOf('nurse') !== -1 || names.indexOf('看護師') !== -1) return '看護';
        return '';
    }

    function driverAwareInfo(info, staff) {
        const role = roleDisplayName(staff);
        if (!info || !role) return info;
        const raw = String(info.label || '');
        let label;
        if (raw.indexOf('デイ') === 0) {
            label = role + raw.slice(2);
        } else if (role === '看護') {
            // 看護師は早番・遅番・訪問の札をそのまま残す（何の勤務か分かるように）
            return info;
        } else {
            const m = raw.match(/\d{1,2}:\d{2}\s*[-〜~]\s*\d{1,2}:\d{2}/);
            label = m ? role + m[0] : role;
        }
        return Object.assign({}, info, { label: label, title: info.title || raw });
    }

    // ケアスタッフ 1 セルの勤務部分
    function careShiftCellHtml(dateStr, s) {
        const assignment = shiftMap[dateStr] ? shiftMap[dateStr][s.id] : null;
        if (isPlanOnlyStaff(s)) {
            // 役員・事務は自動作成の対象外。クリックで予定を選んで入れる
            if (assignment === 'exec_off') return '<span class="badge badge-off">休</span>';
            if (assignment && assignment.indexOf('exec:') === 0) {
                return `<span class="badge" style="background:#fef3c7;color:#92400e">`
                     + `${escapeHtml(assignment.slice(5))}</span>`;
            }
            return PLAN_PLACEHOLDER;
        }
        if (!assignment || assignment === 'off') {
            return offCellHtml(dateStr, s);
        }
        const info = driverAwareInfo(ASSIGNMENT_MAP[assignment], s);
        const isPhone = phoneDutyMap[dateStr] && phoneDutyMap[dateStr][s.id];
        const phoneBadge = isPhone ? ' <span class="badge badge-phone">TEL</span>' : '';
        const deskSlots = deskSlotMap[dateStr] && deskSlotMap[dateStr][s.id];
        let deskLabel = '';
        if (deskSlots && deskSlots.length > 0) {
            const isFullDay = [0, 1, 2, 3].every(i => deskSlots.includes(i));
            if (isFullDay) {
                deskLabel = `<br><span style="font-size:9px;color:#6b7280">相談（終日）</span>`;
            } else {
                const slotTexts = deskSlots.map(si => DESK_SLOT_LABELS[si] || '').filter(Boolean);
                if (slotTexts.length > 0) {
                    deskLabel = `<br><span style="font-size:9px;color:#6b7280">相談 ${slotTexts.join(',')}</span>`;
                }
            }
        }
        const bathRole = bathMap[dateStr] && bathMap[dateStr][s.id];
        const bathDisplay = bathRole ? ` <span class="badge" style="background:#0ea5e9;color:#fff">${bathRole}介助</span>` : '';
        // 休憩の目安（A=11:30 / B=12:30 / C=13:30）
        const brk = breakMap[dateStr] && breakMap[dateStr][s.id];
        const breakDisplay = brk
            ? ` <span class="badge" title="休憩 ${brk}〜" style="background:#fef3c7;color:#92400e">休憩${BREAK_CODES[brk] || brk}</span>`
            : '';
        const badge = info
            ? `<span class="badge ${info.badgeClass}"`
              + (info.title ? ` title="${info.title}"` : '')
              + `>${info.label}</span>`
            : `<span class="badge badge-off">${escapeHtml(assignment)}</span>`;
        // 訪問営業日の早番(7:30-16:30)は既定で午前が訪問。
        //   ただし、その日に別の職員へ午前訪問を割り当てたら早番からは外す
        //   （早番と訪問（午前）を分けて動かせるようにするため）。
        // 訪問へ出る時間帯（明示指定）。元のシフト表示の下に付ける。
        const slot = visitMap[dateStr] && visitMap[dateStr][s.id];
        if (slot === 'none') return `${badge}${bathDisplay}${breakDisplay}${phoneBadge}`
                                  + `${parkingBadge(dateStr, s.id)}${deskLabel}`;
        const slotNote = slot
            ? `<br><span class="badge visit-chip" draggable="true" data-date="${dateStr}"`
              + ` data-staff="${s.id}" data-slot="${slot}"`
              + ` title="この札を別の職員のマスへドラッグすると、訪問だけを移せます"`
              + ` style="background:#dbeafe;color:#1d4ed8;cursor:grab">訪問（${slot === 'am' ? '午前' : '午後'}）</span>`
            : '';
        // 早番に自動で訪問（午前）は付けない（ユーザー依頼 2026-08 のルール変更）
        //   ただし訪問の枠（訪問のみ／兼務）で入っている人には、分かるように札を出す
        let autoVisitNote = '';
        if (!slot && assignment !== 'visit_full') {   // 終日訪問は名前で分かるので札なし
            if (VISIT_AM_SET.has(assignment)) {
                autoVisitNote = `<br><span class="badge" style="background:#dbeafe;color:#1d4ed8">訪問（午前）</span>`;
            } else if (VISIT_PM_SET.has(assignment)) {
                autoVisitNote = `<br><span class="badge" style="background:#e0e7ff;color:#4338ca">訪問（午後）</span>`;
            }
        }
        const visitNote = slotNote || autoVisitNote;
        return `${badge}${bathDisplay}${breakDisplay}${phoneBadge}${parkingBadge(dateStr, s.id)}${visitNote}${deskLabel}`;
    }

    // 職員名セル（資格併記＋シフト固定トグル）
    function nameCellHtml(s, showQual) {
        const quals = (s.qualifications || []).join('/');
        const qualLabel = (showQual && quals)
            ? `<br><span style="font-weight:normal;font-size:9px;color:#9ca3af">${escapeHtml(quals)}</span>` : '';
        // 依頼文28: この月のシフトを固定（再生成の対象外）にするトグル
        const isFixed = fixedSet.has(s.id);
        const fixToggle =
            `<br><label class="fix-toggle" style="font-weight:normal;font-size:10px;cursor:pointer;white-space:nowrap;color:${isFixed ? '#dc2626' : '#9ca3af'}"`
            + ` title="ONにすると ${year}年${month}月 のこの職員のシフトを固定し、再生成しても変更しません">`
            + `<input type="checkbox" ${isFixed ? 'checked' : ''} onchange="toggleShiftFix(${s.id}, this.checked)" style="vertical-align:middle"> ${isFixed ? '固定中' : '固定'}</label>`;
        return `<td class="staff-name-cell" style="text-align:left;font-weight:600;white-space:nowrap;background:#f9fafb;position:sticky;left:0;z-index:5">${escapeHtml(s.name)}${qualLabel}${fixToggle}</td>`;
    }

    let html = '<thead>' + sectionTitleRow('介護スタッフ') + headerRowHtml() + '</thead><tbody>';

    // --- 介護スタッフ: 職員行 ---
    careStaff.forEach(s => {
        let work = 0;
        let r = '<tr>' + nameCellHtml(s, true);
        dayMeta.forEach(m => {
            const _a = shiftMap[m.dateStr] ? shiftMap[m.dateStr][s.id] : null;
            const isExec = isPlanOnlyStaff(s);
            if (_a && _a !== 'off' && _a !== 'exec_off') work++;
            const _drag = (!isExec && _a && _a !== 'off') ? ' draggable="true"' : '';
            const _grp = isExec ? 'plan' : 'care';
            const _cur = isExec ? ' style="cursor:pointer"' : '';
            r += `<td class="staff-cell shift-cell ${m.colClass}" data-date="${m.dateStr}" data-staff="${s.id}"`
               + ` data-group="${_grp}" data-assignment="${_a || ''}"${_drag}${_cur}>`
               + `${careCellHtml(m.dateStr, s)}</td>`;
        });
        r += `<td class="date-cell" style="font-weight:bold">${work}</td></tr>`;
        html += r;
    });

    // --- 介護スタッフ: サマリー行（日付ごとの配置数）---
    const careSummaryRows = [
        ['デイ午前', DAY_AM_SET, 'understaffed_day_am', true],
        ['デイ午後', DAY_PM_SET, 'understaffed_day_pm', true],
        ['訪問午前', VISIT_AM_SET, 'understaffed_visit_am', false],
        ['訪問午後', VISIT_PM_SET, 'understaffed_visit_pm', false],
        ['兼務者数', DUAL_SET, 'dual_shortage', false],
    ];
    careSummaryRows.forEach(([label, set, warnType, excludeNursePt, earlyCountsOnVisitDay]) => {
        let r = `<tr><td class="staff-name-cell" style="text-align:left;font-weight:700;background:#eef2ff;position:sticky;left:0;z-index:5">${label}</td>`;
        dayMeta.forEach(m => {
            let cnt = 0;
            careStaff.forEach(s => {
                const a = shiftMap[m.dateStr] ? shiftMap[m.dateStr][s.id] : null;
                const slotV = visitMap[m.dateStr] && visitMap[m.dateStr][s.id];
                if (label === '訪問午前' && slotV === 'am') cnt++;
                else if (label === '訪問午後' && slotV === 'pm') cnt++;
                else if (a && set.has(a) && !(excludeNursePt && nursePtIds.has(s.id))) cnt++;
            });
            const warn = (data.warnings || []).some(w => w.date === m.dateStr && w.warning_type === warnType);
            r += `<td class="staff-cell ${warn ? 'summary-warning' : m.colClass}" style="font-weight:600">${cnt}</td>`;
        });
        r += '<td class="date-cell"></td></tr>';
        html += r;
    });
    // オンコール行
    {
        let r = `<tr><td class="staff-name-cell" style="text-align:left;font-weight:700;background:#eef2ff;position:sticky;left:0;z-index:5">オンコール</td>`;
        const oncallCandidates = (data.staff_list || []).filter(s => s.department !== 'cooking');
        dayMeta.forEach(m => {
            const n = oncallMap[m.dateStr] || '';
            const opts = ['<option value="">-</option>'].concat(
                oncallCandidates.map(s =>
                    `<option value="${s.id}" ${s.name === n ? 'selected' : ''}>${escapeHtml(s.name)}</option>`)
            ).join('');
            r += `<td class="staff-cell ${m.colClass}" style="font-size:11px">`
               + `<select class="oncall-select" data-date="${m.dateStr}"`
               + ` style="max-width:92px;font-size:10px;border:1px solid #e5e7eb;border-radius:4px;padding:1px 2px">${opts}</select></td>`;
        });
        r += '<td class="date-cell"></td></tr>';
        html += r;
    }

    // --- 調理スタッフセクション ---
    if (hasCooking) {
        // 介護・看護と調理の間にも横スライドバーを置く（ユーザー依頼 2026-08）
        // ※スライダーは「中の要素」を左に固定する。セル(td)は表と同じ幅のため、
        //   セル自体を sticky にしても動かせず、横スクロールで流れてしまう。
        html += `<tr><td colspan="${totalCols}" style="padding:6px 0;border:none;background:#fff">`
             + `<div class="proxy-slider" style="position:sticky;left:0">`
             + `<div class="slider-thumb"></div></div></td></tr>`;
        html += sectionTitleRow('調理スタッフ');
        html += headerRowHtml();

        cookingStaff.forEach(s => {
            let work = 0;
            let r = '<tr>' + nameCellHtml(s, false);
            dayMeta.forEach(m => {
                const a = shiftMap[m.dateStr] ? shiftMap[m.dateStr][s.id] : null;
                let cell;
                if (a && a !== 'cook_off') {
                    work++;
                    const info = ASSIGNMENT_MAP[a];
                    const baseBadge = info
                        ? `<span class="badge ${info.badgeClass}">${info.label}</span>`
                        : `<span class="badge badge-off">${escapeHtml(a)}</span>`;
                    cell = `${baseBadge}${parkingBadge(m.dateStr, s.id)}`;
                } else {
                    cell = offCellHtml(m.dateStr, s);
                }
                cell += planLines(m.dateStr, s.id);
                const _drag = (a && a !== 'cook_off') ? ' draggable="true"' : '';
                r += `<td class="staff-cell shift-cell ${m.colClass}" data-date="${m.dateStr}" data-staff="${s.id}"`
                   + ` data-group="cooking" data-assignment="${a || ''}"${_drag}>${cell}</td>`;
            });
            r += `<td class="date-cell" style="font-weight:bold">${work}</td></tr>`;
            html += r;
        });

        // 調理配置数 行
        let r = `<tr><td class="staff-name-cell" style="text-align:left;font-weight:700;background:#fff7ed;position:sticky;left:0;z-index:5">調理配置数</td>`;
        dayMeta.forEach(m => {
            let cnt = 0;
            cookingStaff.forEach(s => {
                const a = shiftMap[m.dateStr] ? shiftMap[m.dateStr][s.id] : null;
                if (a && a !== 'cook_off') cnt++;
            });
            const warn = (data.warnings || []).some(w => w.date === m.dateStr && (w.warning_type || '').startsWith('understaffed_cook'));
            r += `<td class="staff-cell ${warn ? 'summary-warning' : m.colClass}" style="font-weight:600">${cnt}</td>`;
        });
        r += '<td class="date-cell"></td></tr>';
        html += r;
    }

    html += '</tbody>';

    table.innerHTML = html;
    initShiftDragAndDrop();
    syncTableScrollbars();
    table.className = 'calendar-table';
}

/* ============================================
   警告バナー描画
   ============================================ */
function renderWarnings(warnings) {
    const container = document.getElementById('warnings-container');
    if (!container) return;

    if (!warnings || warnings.length === 0) {
        hideElement('warnings-container');
        return;
    }

    // 警告はいつも閉じた状態で出す（2026-12-23 依頼「警告は常に閉じといて」）。
    //   「開く」を押したときだけ、その画面を見ているあいだ開いておく（読み込み直すとまた閉じる）。
    const wKey = `shiftWarnOpen_${currentYear}_${currentMonth}`;
    window.__warnOpen = window.__warnOpen || {};
    const closed = !window.__warnOpen[wKey];
    container.dataset.warnKey = wKey;
    if (closed) {
        container.innerHTML = '<div class="bg-red-50 border-l-4 border-red-500 rounded-lg px-4 py-2 flex items-center justify-between">'
            + `<span class="text-red-800 font-bold">条件未達の警告 ${warnings.length}件（閉じています）</span>`
            + '<button type="button" id="warnings-open-btn" class="text-sm text-red-700 underline hover:text-red-900">開く</button>'
            + '</div>';
        const ob = document.getElementById('warnings-open-btn');
        if (ob) ob.addEventListener('click', () => {
            window.__warnOpen[wKey] = true;
            renderWarnings(warnings);
        });
        showElement('warnings-container');
        return;
    }

    let html = '<div class="bg-red-50 border-l-4 border-red-500 rounded-lg p-4 relative">';
    html += '<button type="button" id="warnings-close-btn" title="警告を閉じる" class="absolute top-2 right-3 bg-white border border-red-300 text-red-700 hover:bg-red-100 text-sm font-bold rounded px-3 py-1">閉じる</button>';
    html += '<div class="flex items-start pr-20">';
    html += '<div class="flex-shrink-0">';
    html += '<svg class="w-6 h-6 text-red-500 mt-0.5" fill="none" viewBox="0 0 24 24" stroke="currentColor">';
    html += '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-2.5L13.732 4c-.77-.833-1.964-.833-2.732 0L4.082 16.5c-.77.833.192 2.5 1.732 2.5z"/>';
    html += '</svg>';
    html += '</div>';
    html += '<div class="ml-3">';
    html += '<h3 class="text-lg font-bold text-red-800 mb-2">条件未達の警告</h3>';
    html += '<ul class="space-y-1">';

    warnings.forEach(w => {
        const dateParts = w.date.split('-');
        const displayDate = `${parseInt(dateParts[1])}月${parseInt(dateParts[2])}日`;
        html += `<li class="text-red-700 text-base">&#9888; ${displayDate}: ${escapeHtml(w.message)}</li>`;
    });

    html += '</ul>';
    html += '</div>';
    html += '</div>';
    html += '</div>';

    container.innerHTML = html;
    const cb = document.getElementById('warnings-close-btn');
    if (cb) cb.addEventListener('click', () => {
        window.__warnOpen[wKey] = false;
        renderWarnings(warnings);
    });
    showElement('warnings-container');
}

/* ============================================
   Googleカレンダー取り込み（読み取りのみ）
   職員の編集画面で「Googleカレンダー連携」にURLを入れた職員ぶんをまとめて取り込む。
   ユーザー依頼 2026-08:「前垣茜のみGoogleカレンダー連動して」。
   ボタンは常に出し、URL未登録なら押したときに設定手順を出す
   （隠すと「取り込みはどこ？」となって設定に辿り着けないため）。
   ============================================ */
function showGcalMessage(text, ok) {
    const box = document.getElementById('gcal-msg');
    if (!box) return;
    box.textContent = text;
    box.className = 'mb-4 px-4 py-3 rounded-lg border font-medium ' + (ok
        ? 'bg-green-50 border-green-300 text-green-800'
        : 'bg-red-50 border-red-300 text-red-800');
    box.classList.remove('hidden');
}

function importGoogleCalendar() {
    const btn = document.getElementById('gcal-import-btn');
    const year = parseInt(document.getElementById('year-select').value);
    const month = parseInt(document.getElementById('month-select').value);
    if (btn) btn.disabled = true;
    showGcalMessage('予定を読み込んでいます...', true);

    fetchWithCsrf('/api/staff-plans/google-import-all', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ year: year, month: month }),
    })
        .then(res => res.json().then(j => ({ ok: res.ok, j: j })))
        .then(({ ok, j }) => {
            if (!ok) throw new Error(j.error || '取り込めませんでした。');
            showGcalMessage(importDiffMessage(month, j), true);
            loadShifts(year, month);
        })
        .catch(err => showGcalMessage(err.message, false))
        .finally(() => { if (btn) btn.disabled = false; });
}

/* ============================================
   エクスポート
   ============================================ */
function exportShift(format) {
    if (!currentGenerationId) {
        alert('エクスポートするシフトデータがありません。先にシフトを生成してください。');
        return;
    }
    window.location.href = `/api/export/${currentGenerationId}/${format}?t=${Date.now()}`;
}

// PDF出力（4種: group=care|cooking, half=first|second）
function exportPdf(group, half) {
    if (!currentGenerationId) {
        alert('エクスポートするシフトデータがありません。先にシフトを生成してください。');
        return;
    }
    window.location.href = `/api/export/${currentGenerationId}/pdf?group=${group}&half=${half}&t=${Date.now()}`;
}

// 個別PDF: 職員選択プルダウンを在籍職員で埋める
function populateIndividualStaffSelect() {
    const sel = document.getElementById('individual-staff-select');
    if (!sel) return;
    sel.innerHTML = '';
    if (!currentStaffList.length) {
        const opt = document.createElement('option');
        opt.value = '';
        opt.textContent = '職員なし';
        sel.appendChild(opt);
        return;
    }
    currentStaffList.forEach(s => {
        const opt = document.createElement('option');
        opt.value = s.id;
        opt.textContent = s.name;
        sel.appendChild(opt);
    });
}

// 個別PDF: 在籍職員全員を「1人1ファイルのPDF」にしてZIPで出力
function exportPdfIndividualAll() {
    if (!currentGenerationId) {
        alert('エクスポートするシフトデータがありません。先にシフトを生成してください。');
        return;
    }
    window.location.href = `/api/export/${currentGenerationId}/pdf-individual?t=${Date.now()}`;
}

// 個別PDF: 選択した職員1名だけを出力
function exportPdfIndividualOne() {
    if (!currentGenerationId) {
        alert('エクスポートするシフトデータがありません。先にシフトを生成してください。');
        return;
    }
    const sel = document.getElementById('individual-staff-select');
    const sid = sel ? sel.value : '';
    if (!sid) {
        alert('職員を選択してください。');
        return;
    }
    window.location.href = `/api/export/${currentGenerationId}/pdf-individual?staff_id=${sid}&t=${Date.now()}`;
}

// Excel出力（4分割: group=care|cooking, half=first|second）
function exportExcelSplit(group, half) {
    if (!currentGenerationId) {
        alert('エクスポートするシフトデータがありません。先にシフトを生成してください。');
        return;
    }
    window.location.href = `/api/export/${currentGenerationId}/excel?group=${group}&half=${half}&t=${Date.now()}`;
}

// 依頼文23-B: 手直しExcelをアップロードしてPDF化（保存データは変更しない）
function excelToPdf() {
    const fileInput = document.getElementById('excel-to-pdf-file');
    const group = document.getElementById('excel-to-pdf-group').value;
    const half = document.getElementById('excel-to-pdf-half').value;
    if (!fileInput || !fileInput.files || fileInput.files.length === 0) {
        alert('Excelファイルを選択してください。');
        return;
    }
    const formData = new FormData();
    formData.append('file', fileInput.files[0]);
    formData.append('group', group);
    formData.append('half', half);

    // FormData送信ではContent-Typeをブラウザに任せる（境界付与のため）。CSRFのみ手動付与。
    fetch('/api/export/excel-to-pdf', {
        method: 'POST',
        headers: { 'X-CSRFToken': getCsrfToken() },
        body: formData,
    })
        .then(async (response) => {
            if (!response.ok) {
                let msg = 'PDFの作成に失敗しました。';
                try {
                    const err = await response.json();
                    if (err && err.error) msg = err.error;
                } catch (e) { /* ignore */ }
                throw new Error(msg);
            }
            const disposition = response.headers.get('Content-Disposition') || '';
            let filename = 'シフト表.pdf';
            // filename*=UTF-8''<percent-encoded> を優先（日本語名）、無ければ filename= にフォールバック
            const mStar = disposition.match(/filename\*=UTF-8''([^;]+)/i);
            const mPlain = disposition.match(/filename="?([^";]+)"?/i);
            if (mStar && mStar[1]) {
                filename = decodeURIComponent(mStar[1]);
            } else if (mPlain && mPlain[1]) {
                filename = mPlain[1];
            }
            const blob = await response.blob();
            const url = window.URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            a.remove();
            window.URL.revokeObjectURL(url);
        })
        .catch((error) => {
            console.error('Error creating PDF from Excel:', error);
            alert(error.message || 'PDFの作成に失敗しました。');
        });
}

/* ============================================
   依頼文41: 手修正Excel → アプリに反映（確認→範囲限定上書き）
   ============================================ */
let _shiftReflectToken = null;

function shiftReflectPreview() {
    const fileInput = document.getElementById('shift-reflect-file');
    const group = document.getElementById('shift-reflect-group').value;
    const half = document.getElementById('shift-reflect-half').value;
    if (!fileInput || !fileInput.files || fileInput.files.length === 0) {
        alert('Excelファイルを選択してください。');
        return;
    }
    const formData = new FormData();
    formData.append('file', fileInput.files[0]);
    formData.append('group', group);
    formData.append('half', half);
    fetch('/api/shift/upload-preview', {
        method: 'POST',
        headers: { 'X-CSRFToken': getCsrfToken() },
        body: formData,
    })
        .then(async (response) => {
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                let msg = data.error || '読み取りに失敗しました。';
                if (data.errors && data.errors.length) msg += '\n\n' + data.errors.join('\n');
                throw new Error(msg);
            }
            _shiftReflectToken = data.token;
            renderShiftReflectModal(data);
        })
        .catch((error) => {
            console.error('upload-preview error:', error);
            alert(error.message || '読み取りに失敗しました。');
        });
}

function renderShiftReflectModal(data) {
    const summary = document.getElementById('shift-reflect-summary');
    summary.textContent = `${data.year}年${data.month}月 ${data.group_label} ${data.range_label}：`
        + `変更されるセル ${data.diff_count}件` + (data.unparseable.length ? `／解釈できないセル ${data.unparseable.length}件` : '');

    const unp = document.getElementById('shift-reflect-unparseable');
    if (data.unparseable && data.unparseable.length) {
        let h = '<div class="font-bold mb-1">⚠ 解釈できないセル（反映時はこのセルだけ上書きせず元のまま保持します）:</div><ul class="list-disc ml-5">';
        data.unparseable.forEach(u => {
            h += `<li>${escapeHtml(u.name)} ${escapeHtml(u.date)}: 「${escapeHtml(u.text)}」</li>`;
        });
        h += '</ul>';
        unp.innerHTML = h;
        showElement('shift-reflect-unparseable');
    } else {
        hideElement('shift-reflect-unparseable');
    }

    const box = document.getElementById('shift-reflect-diffs');
    if (!data.diffs || data.diffs.length === 0) {
        box.innerHTML = '<p class="text-gray-500">変更されるセルはありません（現在の保存内容と同じです）。</p>';
    } else {
        let h = '<table class="w-full text-sm border-collapse"><thead><tr class="bg-gray-100">'
            + '<th class="border border-gray-300 px-2 py-1 text-left">職員</th>'
            + '<th class="border border-gray-300 px-2 py-1 text-left">日付</th>'
            + '<th class="border border-gray-300 px-2 py-1 text-left">現在</th>'
            + '<th class="border border-gray-300 px-2 py-1 text-left">変更後</th></tr></thead><tbody>';
        data.diffs.forEach(d => {
            h += '<tr>'
                + `<td class="border border-gray-300 px-2 py-1">${escapeHtml(d.name)}</td>`
                + `<td class="border border-gray-300 px-2 py-1">${escapeHtml(d.date)}</td>`
                + `<td class="border border-gray-300 px-2 py-1 text-gray-500">${escapeHtml(d.from)}</td>`
                + `<td class="border border-gray-300 px-2 py-1 font-semibold text-amber-700">${escapeHtml(d.to)}</td>`
                + '</tr>';
        });
        h += '</tbody></table>';
        box.innerHTML = h;
    }
    const applyBtn = document.getElementById('shift-reflect-apply-btn');
    applyBtn.disabled = (data.diff_count === 0);
    applyBtn.classList.toggle('opacity-50', data.diff_count === 0);
    showElement('shift-reflect-modal');
    document.getElementById('shift-reflect-modal').classList.add('flex');
}

function shiftReflectCancel() {
    _shiftReflectToken = null;
    hideElement('shift-reflect-modal');
}

function shiftReflectApply() {
    if (!_shiftReflectToken) { shiftReflectCancel(); return; }
    const btn = document.getElementById('shift-reflect-apply-btn');
    btn.disabled = true; btn.textContent = '反映中...';
    fetch('/api/shift/upload-apply', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrfToken() },
        body: JSON.stringify({ token: _shiftReflectToken }),
    })
        .then(async (response) => {
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                let msg = data.error || '反映に失敗しました。';
                if (data.errors && data.errors.length) msg += '\n\n' + data.errors.join('\n');
                throw new Error(msg);
            }
            shiftReflectCancel();
            alert(`${data.message}\n\n条件未達の警告: ${data.warning_count}件`);
            // カレンダーを再読込して反映内容・再計算警告を表示
            if (typeof loadShifts === 'function') {
                loadShifts();
            } else {
                window.location.reload();
            }
        })
        .catch((error) => {
            console.error('upload-apply error:', error);
            alert(error.message || '反映に失敗しました。');
        })
        .finally(() => {
            btn.disabled = false; btn.textContent = '反映する';
        });
}

/* ============================================
   シフト確定
   ============================================ */
function renderConfirmation(conf) {
    const el = document.getElementById('confirmation-status');
    const confirmBtn = document.getElementById('confirm-btn');
    const unconfirmBtn = document.getElementById('unconfirm-btn');
    const confirmed = !!(conf && conf.confirmed_at);
    if (el) {
        if (confirmed) {
            const who = conf.confirmed_role || conf.confirmed_by || '';
            el.textContent = `確定済み｜確定者：${who}／確定日時：${conf.confirmed_at}（再生成するには確定解除が必要です）`;
            el.classList.remove('hidden');
        } else {
            el.textContent = '';
            el.classList.add('hidden');
        }
    }
    // 確定中は「確定」ボタンを隠し「確定解除」を表示
    if (confirmBtn) confirmBtn.classList.toggle('hidden', confirmed);
    if (unconfirmBtn) unconfirmBtn.classList.toggle('hidden', !confirmed);
}

function confirmShift() {
    if (!currentYear || !currentMonth) {
        alert('確定するシフトがありません。先にシフトを表示・生成してください。');
        return;
    }
    if (!confirm(`${currentYear}年${currentMonth}月のシフトを確定しますか？（同じ月で再度確定すると最新の確定者・日時に上書きされます）`)) {
        return;
    }
    fetchWithCsrf(`/api/shifts/${currentYear}/${currentMonth}/confirm`, { method: 'POST' })
        .then(response => {
            if (!response.ok) {
                return response.json().then(err => {
                    throw new Error(err.error || err.message || '確定に失敗しました');
                });
            }
            return response.json();
        })
        .then(conf => {
            renderConfirmation(conf);
            alert('シフトを確定しました。');
        })
        .catch(error => {
            alert('確定に失敗しました: ' + error.message);
            console.error('Error confirming shift:', error);
        });
}

function unconfirmShift() {
    if (!currentYear || !currentMonth) return;
    if (!confirm(`${currentYear}年${currentMonth}月の確定を解除しますか？（解除すると再生成できるようになります）`)) {
        return;
    }
    fetchWithCsrf(`/api/shifts/${currentYear}/${currentMonth}/confirm`, { method: 'DELETE' })
        .then(response => {
            if (!response.ok) throw new Error('確定解除に失敗しました');
            return response.json();
        })
        .then(() => {
            renderConfirmation(null);
            alert('確定を解除しました。');
        })
        .catch(error => {
            alert('確定解除に失敗しました: ' + error.message);
            console.error('Error unconfirming shift:', error);
        });
}

/* ============================================
   休み希望管理（職員フォーム用）
   ============================================ */

// 希望（休み希望・出勤可能日）の「いつ・誰が入れたか」の1行。
//   ユーザー依頼 2026-09:「登録したら登録日時も出るように」。
//   created_at が空なのは、この機能より前から入っている行。
function requestStampHtml(d) {
    const who = d.created_by === 'staff' ? '本人が登録' : '事務所が登録';
    const when = d.created_at ? d.created_at : '登録日時 —';
    return `<span class="block text-xs text-gray-500 mt-0.5">${when}・${who}</span>`;
}

function loadDayoffs(staffId) {
    const container = document.getElementById('dayoff-list');
    if (!container) return;

    fetch(`/api/staff/${staffId}/dayoffs`)
        .then(response => {
            if (!response.ok) throw new Error('取得に失敗しました');
            return response.json();
        })
        .then(data => {
            const dayoffs = data.dayoffs || data || [];
            if (dayoffs.length === 0) {
                container.innerHTML = '<p class="text-gray-400 text-sm">休み希望はまだ登録されていません。</p>';
                return;
            }

            let html = '';
            dayoffs.sort((a, b) => a.date.localeCompare(b.date));

            dayoffs.forEach(d => {
                const dateParts = d.date.split('-');
                const displayDate = `${dateParts[0]}年${parseInt(dateParts[1])}月${parseInt(dateParts[2])}日`;
                const dateObj = new Date(parseInt(dateParts[0]), parseInt(dateParts[1]) - 1, parseInt(dateParts[2]));
                const dow = DAY_NAMES[dateObj.getDay()];

                html += `<div class="flex items-center justify-between bg-gray-50 rounded-lg px-4 py-3 border border-gray-200">`;
                html += `<span class="text-base font-medium text-gray-700">${displayDate}(${dow})`;
                html += requestStampHtml(d);
                html += `</span>`;
                html += `<button onclick="deleteDayoff(${staffId}, ${d.id})" `;
                html += `class="bg-red-100 hover:bg-red-200 text-red-700 font-medium py-1 px-4 rounded-lg transition-colors text-sm">`;
                html += '削除</button>';
                html += '</div>';
            });

            container.innerHTML = html;
        })
        .catch(error => {
            container.innerHTML = '<p class="text-red-500 text-sm">休み希望の読み込みに失敗しました。</p>';
            console.error('Error loading dayoffs:', error);
        });
}

function addDayoff(staffId) {
    const dateInput = document.getElementById('dayoff-date');
    if (!dateInput || !dateInput.value) {
        alert('日付を選択してください。');
        return;
    }

    const date = dateInput.value;

    fetchWithCsrf(`/api/staff/${staffId}/dayoff`, {
        method: 'POST',
        body: JSON.stringify({ date: date }),
    })
        .then(response => {
            if (!response.ok) {
                return response.json().then(err => {
                    throw new Error(err.error || err.message || '追加に失敗しました');
                });
            }
            return response.json();
        })
        .then(() => {
            dateInput.value = '';
            loadDayoffs(staffId);
        })
        .catch(error => {
            alert('休み希望の追加に失敗しました: ' + error.message);
            console.error('Error adding dayoff:', error);
        });
}

function deleteDayoff(staffId, dayoffId) {
    if (!confirm('この休み希望を削除してもよろしいですか？')) {
        return;
    }

    fetchWithCsrf(`/api/staff/${staffId}/dayoff/${dayoffId}`, {
        method: 'DELETE',
    })
        .then(response => {
            if (!response.ok) throw new Error('削除に失敗しました');
            loadDayoffs(staffId);
        })
        .catch(error => {
            alert('休み希望の削除に失敗しました: ' + error.message);
            console.error('Error deleting dayoff:', error);
        });
}

/* ============================================
   出勤可能日管理（職員フォーム用）
   ============================================ */

function loadWorkableDates(staffId) {
    const container = document.getElementById('workable-date-list');
    if (!container) return;

    fetch(`/api/staff/${staffId}/workable-dates`)
        .then(response => {
            if (!response.ok) throw new Error('取得に失敗しました');
            return response.json();
        })
        .then(data => {
            const dates = data || [];
            if (dates.length === 0) {
                container.innerHTML = '<p class="text-gray-400 text-sm">出勤可能日は登録されていません（制約なし＝全日出勤可）。</p>';
                return;
            }

            let html = '';
            dates.sort((a, b) => a.date.localeCompare(b.date));

            dates.forEach(d => {
                const dateParts = d.date.split('-');
                const displayDate = `${dateParts[0]}年${parseInt(dateParts[1])}月${parseInt(dateParts[2])}日`;
                const dateObj = new Date(parseInt(dateParts[0]), parseInt(dateParts[1]) - 1, parseInt(dateParts[2]));
                const dow = DAY_NAMES[dateObj.getDay()];

                html += `<div class="flex items-center justify-between bg-gray-50 rounded-lg px-4 py-3 border border-gray-200">`;
                html += `<span class="text-base font-medium text-gray-700">${displayDate}(${dow})`;
                html += requestStampHtml(d);
                html += `</span>`;
                html += `<button onclick="deleteWorkableDate(${staffId}, ${d.id})" `;
                html += `class="bg-red-100 hover:bg-red-200 text-red-700 font-medium py-1 px-4 rounded-lg transition-colors text-sm">`;
                html += '削除</button>';
                html += '</div>';
            });

            container.innerHTML = html;
        })
        .catch(error => {
            container.innerHTML = '<p class="text-red-500 text-sm">出勤可能日の読み込みに失敗しました。</p>';
            console.error('Error loading workable dates:', error);
        });
}

function setWorkableMode(staffId, mode) {
    fetchWithCsrf(`/api/staff/${staffId}/workable-mode`, {
        method: 'POST',
        body: JSON.stringify({ mode: mode }),
    })
        .then(response => {
            if (!response.ok) throw new Error('保存に失敗しました');
            return response.json();
        })
        .catch(error => {
            alert('出勤可能日の扱いの保存に失敗しました: ' + error.message);
            console.error('Error saving workable mode:', error);
        });
}

function addWorkableDate(staffId) {
    const dateInput = document.getElementById('workable-date');
    if (!dateInput || !dateInput.value) {
        alert('日付を選択してください。');
        return;
    }

    const date = dateInput.value;

    fetchWithCsrf(`/api/staff/${staffId}/workable-date`, {
        method: 'POST',
        body: JSON.stringify({ date: date }),
    })
        .then(response => {
            if (!response.ok) {
                return response.json().then(err => {
                    throw new Error(err.error || err.message || '追加に失敗しました');
                });
            }
            return response.json();
        })
        .then(() => {
            dateInput.value = '';
            loadWorkableDates(staffId);
        })
        .catch(error => {
            alert('出勤可能日の追加に失敗しました: ' + error.message);
            console.error('Error adding workable date:', error);
        });
}

function deleteWorkableDate(staffId, wdId) {
    if (!confirm('この出勤可能日を削除してもよろしいですか？')) {
        return;
    }

    fetchWithCsrf(`/api/staff/${staffId}/workable-date/${wdId}`, {
        method: 'DELETE',
    })
        .then(response => {
            if (!response.ok) throw new Error('削除に失敗しました');
            loadWorkableDates(staffId);
        })
        .catch(error => {
            alert('出勤可能日の削除に失敗しました: ' + error.message);
            console.error('Error deleting workable date:', error);
        });
}

/* ============================================
   配置ルール管理（設定ページ用）
   ============================================ */

function togglePlacementRuleActive(ruleId, isActive) {
    fetchWithCsrf(`/api/placement_rules/${ruleId}`, {
        method: 'PUT',
        body: JSON.stringify({ is_active: isActive }),
    })
        .then(response => {
            if (!response.ok) throw new Error('更新に失敗しました');
            return response.json();
        })
        .catch(error => {
            alert('配置ルールの更新に失敗しました: ' + error.message);
            console.error('Error updating placement rule:', error);
        });
}

function deletePlacementRule(ruleId) {
    if (!confirm('この配置ルールを削除してもよろしいですか？')) return;

    fetchWithCsrf(`/api/placement_rules/${ruleId}`, {
        method: 'DELETE',
    })
        .then(response => {
            if (!response.ok) throw new Error('削除に失敗しました');
            location.reload();
        })
        .catch(error => {
            alert('配置ルールの削除に失敗しました: ' + error.message);
        });
}

function addPlacementRule() {
    const name = document.getElementById('new-rule-name').value.trim();
    const ruleType = document.getElementById('new-rule-type').value;
    const timeStart = document.getElementById('new-rule-time-start').value;
    const timeEnd = document.getElementById('new-rule-time-end').value;
    const minCount = parseInt(document.getElementById('new-rule-min-count').value) || 1;
    const isHard = document.getElementById('new-rule-is-hard').checked;

    if (!name) {
        alert('ルール名を入力してください。');
        return;
    }

    const data = {
        name: name,
        rule_type: ruleType,
        time_start: timeStart,
        time_end: timeEnd,
        min_count: minCount,
        is_hard: isHard,
        target_qualification_ids: [],
        target_gender: '',
    };

    // 資格選択
    if (ruleType === 'qualification_min') {
        const qualSelect = document.querySelectorAll('#new-rule-quals input:checked');
        data.target_qualification_ids = Array.from(qualSelect).map(el => parseInt(el.value));
    }
    // 性別選択
    if (ruleType === 'gender_min') {
        data.target_gender = document.getElementById('new-rule-gender').value || 'male';
    }

    fetchWithCsrf('/api/placement_rules', {
        method: 'POST',
        body: JSON.stringify(data),
    })
        .then(response => {
            if (!response.ok) throw new Error('追加に失敗しました');
            location.reload();
        })
        .catch(error => {
            alert('配置ルールの追加に失敗しました: ' + error.message);
        });
}

// 配置ルールの適用時間帯（開始/終了）を変更して保存
function updatePlacementRuleTime(ruleId, field, value) {
    const body = {};
    body[field] = value;
    fetchWithCsrf(`/api/placement_rules/${ruleId}`, {
        method: 'PUT',
        body: JSON.stringify(body),
    })
        .then(response => {
            if (!response.ok) throw new Error('更新に失敗しました');
        })
        .catch(error => {
            alert('適用時間帯の更新に失敗しました: ' + error.message);
        });
}

function toggleCookingComboActive(ruleId, isActive) {
    fetchWithCsrf(`/api/cooking_combo_rules/${ruleId}`, {
        method: 'PUT',
        body: JSON.stringify({ is_active: isActive }),
    })
        .then(response => {
            if (!response.ok) throw new Error('更新に失敗しました');
        })
        .catch(error => {
            alert('更新に失敗しました: ' + error.message);
        });
}

/* ---- 調理シフト種類マスタ（依頼文21）---- */
function addCookingType() {
    const label = document.getElementById('new-cooking-type-label').value.trim();
    const start = document.getElementById('new-cooking-type-start').value;
    const end = document.getElementById('new-cooking-type-end').value;
    if (!label) { alert('種類の名前を入力してください。'); return; }
    const countsEl = document.getElementById('new-cooking-type-counts');
    const counts = countsEl ? countsEl.checked : true;
    fetchWithCsrf('/api/cooking_types', {
        method: 'POST',
        body: JSON.stringify({
            label: label, start_time: start, end_time: end, counts_as_cooking: counts,
        }),
    })
        .then(r => { if (!r.ok) return r.json().then(j => { throw new Error(j.error || '追加失敗'); }); location.reload(); })
        .catch(e => alert('調理種類の追加に失敗しました: ' + e.message));
}

function updateCookingType(typeId, field, value) {
    const body = {}; body[field] = value;
    fetchWithCsrf(`/api/cooking_types/${typeId}`, { method: 'PUT', body: JSON.stringify(body) })
        .then(r => ensureUpdateOk(r))
        .catch(e => alert('調理種類の更新に失敗しました: ' + e.message));
}

function deleteCookingType(typeId) {
    if (!confirm('この調理シフト種類を削除しますか？')) return;
    fetchWithCsrf(`/api/cooking_types/${typeId}`, { method: 'DELETE' })
        .then(r => { if (!r.ok) return r.json().then(j => { throw new Error(j.error || '削除失敗'); }); location.reload(); })
        .catch(e => alert('削除に失敗しました: ' + e.message));
}

/* ---- 勤務時間マスタ（介護看護・ユーザー依頼 2026-09）----
   時間が流動的に変わるので「何時から何時まで」をここで足す。
   足した枠はシフトカレンダーの手直しパレットに札として出て、
   表のマスへドラッグして入れられる。 */
function addCareTimeSlot() {
    const start = document.getElementById('new-care-time-start').value;
    const end = document.getElementById('new-care-time-end').value;
    const start2 = document.getElementById('new-care-time-start2').value;
    const end2 = document.getElementById('new-care-time-end2').value;
    const breakMin = document.getElementById('new-care-time-break').value;
    const label = document.getElementById('new-care-time-label').value.trim();
    if (!start || !end) { alert('開始時刻と終了時刻を入れてください。'); return; }
    if (start >= end) { alert('終了時刻は開始時刻より後にしてください。'); return; }
    // 中抜け後は「両方入れる」か「両方空」のどちらか
    if (!!start2 !== !!end2) {
        alert('中抜け後の時間は、開始と終了の両方を入れてください（使わないときは両方とも空にしてください）。');
        return;
    }
    if (start2 && start2 < end) {
        alert('中抜け後の時間は、1つめの終了時刻より後から始めてください。');
        return;
    }
    fetchWithCsrf('/api/work-times', {
        method: 'POST',
        body: JSON.stringify({
            label: label, start_time: start, end_time: end,
            start_time2: start2, end_time2: end2, break_minutes: breakMin,
        }),
    })
        .then(r => {
            if (!r.ok) return r.json().then(j => { throw new Error(j.error || '追加失敗'); });
            location.reload();
        })
        .catch(e => alert('勤務時間の追加に失敗しました: ' + e.message));
}

function updateCareTimeSlot(slotId, field, value) {
    const body = {}; body[field] = value;
    fetchWithCsrf(`/api/work-times/${slotId}`, { method: 'PUT', body: JSON.stringify(body) })
        .then(r => {
            if (!r.ok) return r.json().then(j => { throw new Error(j.error || '更新失敗'); });
            location.reload();   // 札の文字（時刻）を作り直すため読み直す
        })
        .catch(e => alert('勤務時間の更新に失敗しました: ' + e.message));
}

function deleteCareTimeSlot(slotId) {
    if (!confirm('この勤務時間を消しますか？')) return;
    fetchWithCsrf(`/api/work-times/${slotId}`, { method: 'DELETE' })
        .then(r => {
            if (!r.ok) return r.json().then(j => { throw new Error(j.error || '削除失敗'); });
            location.reload();
        })
        .catch(e => alert('削除に失敗しました: ' + e.message));
}

/* ---- 調理組み合わせマスタ（依頼文21）---- */
function updateCookingComboName(ruleId, name) {
    fetchWithCsrf(`/api/cooking_combo_rules/${ruleId}`, { method: 'PUT', body: JSON.stringify({ name: name }) })
        .then(r => ensureUpdateOk(r))
        .catch(e => alert('名前の更新に失敗しました: ' + e.message));
}

function updateCookingComboPatterns(ruleId) {
    const row = document.querySelector(`[data-combo-row="${ruleId}"]`);
    const patterns = Array.from(row.querySelectorAll('input[type="checkbox"]:checked')).map(el => el.value);
    fetchWithCsrf(`/api/cooking_combo_rules/${ruleId}`, { method: 'PUT', body: JSON.stringify({ allowed_patterns: patterns }) })
        .then(r => ensureUpdateOk(r))
        .catch(e => alert('組み合わせの更新に失敗しました: ' + e.message));
}

function addCookingCombo() {
    const name = document.getElementById('new-combo-name').value.trim();
    const patterns = Array.from(document.querySelectorAll('#new-combo-patterns input[type="checkbox"]:checked')).map(el => el.value);
    if (patterns.length === 0) { alert('含める種類を1つ以上選択してください。'); return; }
    fetchWithCsrf('/api/cooking_combo_rules', {
        method: 'POST',
        body: JSON.stringify({ name: name, allowed_patterns: patterns }),
    })
        .then(r => { if (!r.ok) return r.json().then(j => { throw new Error(j.error || '追加失敗'); }); location.reload(); })
        .catch(e => alert('組み合わせの追加に失敗しました: ' + e.message));
}

function deleteCookingCombo(ruleId) {
    if (!confirm('この組み合わせを削除しますか？')) return;
    fetchWithCsrf(`/api/cooking_combo_rules/${ruleId}`, { method: 'DELETE' })
        .then(r => { if (!r.ok) throw new Error('削除失敗'); location.reload(); })
        .catch(e => alert('削除に失敗しました: ' + e.message));
}

/* ============================================
   ユーティリティ関数
   ============================================ */

function showLoading(text) {
    const el = document.getElementById('loading');
    const textEl = document.getElementById('loading-text');
    if (el) {
        el.classList.remove('hidden');
        if (textEl && text) textEl.textContent = text;
    }
}

function hideLoading() {
    const el = document.getElementById('loading');
    if (el) el.classList.add('hidden');
}

// 要素そのものを出し入れする（手直しバーが上下2か所あるため）
function showEl(el) { if (el) el.classList.remove('hidden'); }
function hideEl(el) { if (el) el.classList.add('hidden'); }

function showElement(id) {
    const el = document.getElementById(id);
    if (el) el.classList.remove('hidden');
}

function hideElement(id) {
    const el = document.getElementById(id);
    if (el) el.classList.add('hidden');
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.appendChild(document.createTextNode(text));
    return div.innerHTML;
}

// 休憩の目安の記号（2026-11-24 ユーザー依頼: 11:30=A / 12:30=B / 13:30=C）
const BREAK_CODES = {'11:30': 'A', '12:30': 'B', '13:30': 'C'};

function isNurseOrPtStaff(staff) {
    // 看護師でも「介護人数に数える」にした人は数える（2026-11）
    if (staff && staff.count_as_care) return false;
    // ドライバー・役員は介護の配置人数に数えない
    if (staff.job_category === 'driver' || isPlanOnlyStaff(staff)) return true;
    const qualificationCodes = new Set(staff.qualification_codes || []);
    if (qualificationCodes.has('nurse') || qualificationCodes.has('pt')) {
        return true;
    }

    const qualificationNames = new Set(staff.qualifications || []);
    return qualificationNames.has('看護師')
        || qualificationNames.has('PT')
        || qualificationNames.has('理学療法士');
}

/* ============================================
   希望の受付（休み希望・出勤可能日）と締め切り
     ユーザー依頼 2026-09:「登録したら登録日時も出るように」
     「締め切り設定できるようにしたい」。
     職員は個人ログインの画面から出し、ここで締め切りと提出状況を見る。
   ============================================ */
// 希望を受け付ける対象の年月。シフト表の年月とは別に持つ。
//   ユーザー指摘 2026-09:「9月に聞くのは10月のシフトです」。
//   9月にシフトを見ている最中でも、集めているのは10月分の希望なので既定は翌月。
const requestPanelState = (() => {
    const now = new Date();
    const d = new Date(now.getFullYear(), now.getMonth() + 1, 1);
    return { year: d.getFullYear(), month: d.getMonth() + 1 };
})();

function requestPanelYearMonth() {
    return { year: requestPanelState.year, month: requestPanelState.month };
}

function shiftRequestPanelMonth(delta) {
    const d = new Date(requestPanelState.year, requestPanelState.month - 1 + delta, 1);
    requestPanelState.year = d.getFullYear();
    requestPanelState.month = d.getMonth() + 1;
    showRequestMsg('', true);
    loadRequestDeadline();
}

function toggleRequestPanel() {
    const body = document.getElementById('req-admin-body');
    if (!body) return;
    body.classList.toggle('hidden');
    const caret = document.getElementById('req-admin-caret');
    if (caret) caret.textContent = body.classList.contains('hidden') ? '▼' : '▲';
    if (!body.classList.contains('hidden')) loadRequestDeadline();
}

function showRequestMsg(text, ok) {
    const n = document.getElementById('req-admin-msg');
    if (!n) return;
    n.textContent = text;
    n.className = 'text-base font-medium ' + (ok ? 'text-green-700' : 'text-red-600');
}

let requestPanelLoaded = false;

function loadRequestDeadline() {
    const ym = requestPanelYearMonth();
    fetch(`/api/request-deadline/${ym.year}/${ym.month}`, { cache: 'no-store' })
        .then(r => { if (!r.ok) throw new Error('取得に失敗しました'); return r.json(); })
        .then(renderRequestPanel)
        .catch(() => {
            const rows = document.getElementById('req-admin-rows');
            if (rows) {
                rows.innerHTML =
                    '<tr><td colspan="7" class="px-3 py-4 text-red-500">受付状況の読み込みに失敗しました。</td></tr>';
            }
        });
}

function renderRequestPanel(data) {
    const monthLabel = document.getElementById('req-deadline-month');
    if (monthLabel) monthLabel.textContent = `${data.year}年${data.month}月`;

    const input = document.getElementById('req-deadline-input');
    if (input) input.value = data.deadline_input || '';

    const chip = document.getElementById('req-admin-chip');
    if (chip) {
        if (data.closed) {
            chip.textContent = `${data.month}月分 締め切り済み`;
            chip.className = 'text-sm px-3 py-1 rounded-full bg-red-100 text-red-700 font-bold';
        } else if (data.deadline) {
            chip.textContent = `${data.month}月分 ${data.deadline} まで`;
            chip.className = 'text-sm px-3 py-1 rounded-full bg-amber-100 text-amber-800 font-bold';
        } else {
            chip.textContent = `${data.month}月分 締め切りなし`;
            chip.className = 'text-sm px-3 py-1 rounded-full bg-gray-100 text-gray-600 font-bold';
        }
    }

    // 何人が提出したか（希望が0件でも「提出」を押せば1人と数える）
    const summary = document.getElementById('req-admin-summary');
    if (summary) {
        const total = (data.staff || []).length;
        const done = data.submitted_count || 0;
        summary.textContent =
            `${data.month}月分の提出: ${done}人 / ${total}人`
            + (done < total ? `（未提出 ${total - done}人）` : '（全員そろいました）');
    }

    const rows = document.getElementById('req-admin-rows');
    if (!rows) return;
    const staff = data.staff || [];
    if (!staff.length) {
        rows.innerHTML = '<tr><td colspan="7" class="px-3 py-4 text-gray-400">職員がいません。</td></tr>';
        return;
    }
    rows.innerHTML = staff.map(s => {
        const modeLabel = s.workable_count === 0
            ? '<span class="text-gray-400">—</span>'
            : (s.mode === 'extra'
                ? '追加・振替（いつものシフトに加えて出勤）'
                : '<span class="text-amber-700 font-bold">限定（この日しか出勤しない）</span>');
        // この機能より前から入っている希望は登録日時を持たないので、
        //   「まだ登録なし」ではなく「登録日時なし」と出す（件数はあるため）。
        const hasAny = s.day_off_count + s.workable_count > 0;
        const when = s.last_submitted_at
            ? escapeHtml(s.last_submitted_at) + (s.submitted_by_staff ? '（本人）' : '（事務所）')
            : (hasAny
                ? '<span class="text-gray-400">登録日時なし（以前に入れたぶん）</span>'
                : '<span class="text-gray-400">まだ登録なし</span>');
        const num = n => n ? `<span class="font-bold text-gray-800">${n}</span>` : '<span class="text-gray-400">0</span>';
        // 提出（ユーザー依頼 2026-09:「希望なしでも 提出ボタン作って」）。
        //   ログインできない職員は本人提出のしようがないので「—」にする。
        let submit;
        if (!s.can_login) {
            submit = '<span class="text-gray-400" title="この職員はログインIDが未発行です">—</span>';
        } else if (s.submit_state === 'submitted') {
            submit = `<span class="text-green-700 font-bold">提出済み</span>`
                + `<span class="block text-xs text-gray-500">${escapeHtml(s.submitted_at)}</span>`;
        } else if (s.submit_state === 'changed') {
            submit = '<span class="text-amber-700 font-bold">提出後に変更</span>'
                + `<span class="block text-xs text-gray-500">${escapeHtml(s.submitted_at)} に提出</span>`;
        } else {
            submit = '<span class="text-red-600 font-bold">未提出</span>';
        }
        return `<tr class="border-b border-gray-100">
            <td class="px-3 py-2"><a class="text-primary-700 underline" href="/staff/${s.staff_id}/edit">${escapeHtml(s.name)}</a></td>
            <td class="px-3 py-2 text-gray-500">${escapeHtml(s.login_id)}</td>
            <td class="px-3 py-2">${submit}</td>
            <td class="px-3 py-2 text-center">${num(s.day_off_count)}</td>
            <td class="px-3 py-2 text-center">${num(s.workable_count)}</td>
            <td class="px-3 py-2 text-sm">${modeLabel}</td>
            <td class="px-3 py-2 text-sm">${when}</td>
        </tr>`;
    }).join('');
}

function putRequestDeadline(value) {
    const ym = requestPanelYearMonth();
    if (!ym) return;
    fetchWithCsrf(`/api/request-deadline/${ym.year}/${ym.month}`, {
        method: 'POST',
        body: JSON.stringify({ deadline: value }),
    })
        .then(r => r.json().then(j => {
            if (!r.ok) throw new Error(j.error || '保存に失敗しました');
            return j;
        }))
        .then(() => {
            showRequestMsg(value ? '締め切りを決めました' : '締め切りなしに戻しました', true);
            loadRequestDeadline();
        })
        .catch(e => showRequestMsg(e.message, false));
}

function saveRequestDeadline() {
    const input = document.getElementById('req-deadline-input');
    if (!input || !input.value) {
        showRequestMsg('締め切りの日時を入れてください', false);
        return;
    }
    putRequestDeadline(input.value);
}

function clearRequestDeadline() {
    putRequestDeadline('');
}


// 予定の取り込み結果（2026-11-24 依頼: 変わったところと新規だけ反映）を文にする
function importDiffMessage(month, j) {
    const parts = [];
    (j.results || []).forEach(x => {
        const d = [];
        if (x.added) d.push(`新規${x.added}件`);
        if (x.updated) d.push(`変更${x.updated}件`);
        if (x.removed) d.push(`削除${x.removed}件`);
        if (d.length) parts.push(`${x.name}さん ` + d.join('・'));
    });
    return parts.length
        ? `${month}月の予定を取り込みました（変わったところだけ）：` + parts.join(' / ')
        : `${month}月の予定に変わったところはありませんでした。`;
}


// ===========================================================================
// マスを押して直す（2026-12-23 依頼「タブの量がおおくてさがせない　全員入力で手直し出来るように」）
//   ・介護・看護: 時間を打ち込んで入れる（同じ時間の札があればそれを使い、無ければ作る）
//   ・休憩: 自動／11:30／12:30／13:30（2026-12-22 依頼「早番の休憩を変えられるように」）
//   ・よく使う札・休み・札の検索
//   自動作成は今までどおり、職員ごとに登録してあるパターンだけを使う（ここで足した時間は使わない）。
// ===========================================================================
let cellEditTarget = null;   // {date, staffId, group}

function cellTimeOptions(selected) {
    const out = [];
    for (let h = 6; h <= 21; h++) {
        for (const m of ['00', '15', '30', '45']) {
            const t = `${h}:${m}`;
            out.push(`<option value="${t}"${t === selected ? ' selected' : ''}>${t}</option>`);
        }
    }
    return out.join('');
}

function frequentCodes(group, limit) {
    const count = {};
    const staffGroup = {};
    ((currentShiftData || {}).staff_list || []).forEach(s => { staffGroup[s.id] = s.department; });
    ((currentShiftData || {}).shifts || []).forEach(x => {
        const g = staffGroup[x.staff_id] === 'cooking' ? 'cooking' : 'care';
        if (g !== group || !x.assignment) return;
        if (['off', 'cook_off', 'exec_off'].indexOf(x.assignment) !== -1) return;
        if (String(x.assignment).indexOf('exec:') === 0) return;
        count[x.assignment] = (count[x.assignment] || 0) + 1;
    });
    return Object.keys(count).sort((a, b) => count[b] - count[a]).slice(0, limit);
}

function paletteItemsFor(group) {
    const pal = (currentShiftData || {}).palette || {};
    return (group === 'cooking' ? pal.cooking : pal.care) || [];
}

function ensureCellEditorModal() {
    let modal = document.getElementById('cell-edit-modal');
    if (modal) return modal;
    modal = document.createElement('div');
    modal.id = 'cell-edit-modal';
    modal.className = 'hidden fixed inset-0 z-50 flex items-center justify-center';
    modal.style.background = 'rgba(0,0,0,0.35)';
    modal.innerHTML = '<div class="bg-white rounded-xl shadow-xl p-5 w-full mx-4" style="max-width:34rem;max-height:90vh;overflow:auto">'
        + '<div class="flex items-center justify-between mb-3">'
        + '<h3 id="cell-edit-title" class="text-lg font-bold text-primary-800"></h3>'
        + '<button type="button" id="cell-edit-close" class="text-gray-500 hover:text-gray-800 text-sm font-bold px-2">閉じる</button>'
        + '</div>'
        + '<div id="cell-edit-now" class="text-sm text-gray-700 mb-3"></div>'
        + '<div id="cell-edit-time" class="mb-4 p-3 rounded-lg bg-gray-50 border border-gray-200">'
        + '<div class="text-sm font-bold text-gray-700 mb-2">時間を打ち込んで入れる</div>'
        + '<div class="flex flex-wrap items-center gap-2 text-sm">'
        + '<select id="cell-edit-start" class="border rounded px-2 py-1"></select><span>〜</span>'
        + '<select id="cell-edit-end" class="border rounded px-2 py-1"></select>'
        + '<label class="ml-2">休憩 <select id="cell-edit-breakmin" class="border rounded px-2 py-1">'
        + '<option value="0">なし</option><option value="30">30分</option><option value="45">45分</option><option value="60">60分</option>'
        + '</select></label>'
        + '<button type="button" id="cell-edit-time-apply" class="bg-primary-600 hover:bg-primary-700 text-white font-bold py-1 px-3 rounded">この時間で入れる</button>'
        + '</div></div>'
        + '<div id="cell-edit-break" class="mb-4 p-3 rounded-lg bg-amber-50 border border-amber-200">'
        + '<div class="text-sm font-bold text-amber-800 mb-2">休憩（A=11:30・B=12:30・C=13:30）</div>'
        + '<div id="cell-edit-break-btns" class="flex flex-wrap gap-2"></div>'
        + '<div class="text-xs text-gray-600 mt-1">「自動」はアプリが並べます（早番は11:30）。選んだ時刻は保存のあとも動かしません。</div>'
        + '</div>'
        + '<div class="mb-2 text-sm font-bold text-gray-700">札から選ぶ</div>'
        + '<input type="search" id="cell-edit-search" class="border border-gray-300 rounded px-2 py-1 text-sm w-full mb-2" placeholder="さがす（例 8:30・早番・訪問）">'
        + '<div id="cell-edit-chips" class="flex flex-wrap gap-2"></div>'
        + '</div>';
    document.body.appendChild(modal);
    modal.addEventListener('click', e => { if (e.target === modal) closeCellEditor(); });
    modal.querySelector('#cell-edit-close').addEventListener('click', closeCellEditor);
    modal.querySelector('#cell-edit-time-apply').addEventListener('click', applyCellTime);
    modal.querySelector('#cell-edit-search').addEventListener('input', renderCellEditorChips);
    modal.querySelector('#cell-edit-chips').addEventListener('click', e => {
        const b = e.target.closest('[data-code]');
        if (!b || !cellEditTarget) return;
        const code = b.dataset.code;
        applyLocalEdit(cellEditTarget.date, cellEditTarget.staffId, code === 'off' ? '' : code);
        delete pendingBreaks[editKey(cellEditTarget.date, cellEditTarget.staffId)];
        updatePendingBadge();
        setEditStatus('入れました（保存を押すと確定します）', 'ok');
        closeCellEditor();
    });
    modal.querySelector('#cell-edit-break-btns').addEventListener('click', e => {
        const b = e.target.closest('[data-break]');
        if (!b || !cellEditTarget) return;
        applyLocalBreak(cellEditTarget.date, cellEditTarget.staffId, b.dataset.break);
        closeCellEditor();
    });
    return modal;
}

function currentCellRow(dateStr, staffId) {
    return ((currentShiftData || {}).shifts || []).find(x => x.date === dateStr && x.staff_id === staffId);
}

function openCellEditor(dateStr, staffId, group) {
    if (!currentShiftData) return;
    cellEditTarget = { date: dateStr, staffId: staffId, group: group };
    const modal = ensureCellEditorModal();
    const staff = (currentShiftData.staff_list || []).find(x => x.id === staffId) || {};
    const md = dateStr.replace(/^\d+-0?/, '').replace(/-0?/, '/');
    modal.querySelector('#cell-edit-title').textContent = `${staff.name || ''}　${md}`;
    const row = currentCellRow(dateStr, staffId);
    const code = row ? row.assignment : '';
    const nowLabel = code ? ((ASSIGNMENT_MAP[code] || {}).label || code) : '休み';
    modal.querySelector('#cell-edit-now').innerHTML = `いま: <b>${nowLabel}</b>`;
    // 時間の打ち込みは介護・看護だけ（調理の種類を増やすと自動作成に影響するため）
    modal.querySelector('#cell-edit-time').style.display = group === 'care' ? '' : 'none';
    if (group === 'care') {
        modal.querySelector('#cell-edit-start').innerHTML = cellTimeOptions('8:30');
        modal.querySelector('#cell-edit-end').innerHTML = cellTimeOptions('12:30');
        modal.querySelector('#cell-edit-breakmin').value = '0';
    }
    // 休憩は介護・看護で、勤務が入っているマスだけ
    const working = code && ['off', 'cook_off', 'exec_off'].indexOf(code) === -1;
    const breakBox = modal.querySelector('#cell-edit-break');
    breakBox.style.display = (group === 'care' && working) ? '' : 'none';
    if (group === 'care' && working) {
        const key = editKey(dateStr, staffId);
        const pending = Object.prototype.hasOwnProperty.call(pendingBreaks, key) ? pendingBreaks[key] : null;
        const cur = pending !== null ? pending : (row.break_manual ? (row.break_start || '') : '');
        const opts = [['', '自動'], ['11:30', 'A 11:30'], ['12:30', 'B 12:30'], ['13:30', 'C 13:30']];
        modal.querySelector('#cell-edit-break-btns').innerHTML = opts.map(([v, lb]) =>
            `<button type="button" data-break="${v}" class="px-3 py-1 rounded border text-sm font-bold `
            + (v === cur ? 'bg-amber-500 text-white border-amber-600' : 'bg-white text-amber-800 border-amber-300')
            + `">${lb}</button>`).join('')
            + (row.break_start ? `<span class="text-xs text-gray-600 self-center">いまの休憩 ${row.break_start}〜</span>` : '');
    }
    modal.querySelector('#cell-edit-search').value = '';
    renderCellEditorChips();
    modal.classList.remove('hidden');
}

function renderCellEditorChips() {
    const modal = document.getElementById('cell-edit-modal');
    if (!modal || !cellEditTarget) return;
    const q = modal.querySelector('#cell-edit-search').value.trim().toLowerCase().replace(/：/g, ':');
    const items = paletteItemsFor(cellEditTarget.group);
    let list;
    if (q) {
        list = items.filter(it => ((it.label || '') + ' ' + (it.title || '')).toLowerCase().indexOf(q) !== -1);
    } else {
        // 何も打っていないときは、その月によく使っている札を上に出す
        const freq = frequentCodes(cellEditTarget.group, 8);
        const byCode = {};
        items.forEach(it => { byCode[it.code] = it; });
        list = freq.map(c => byCode[c]).filter(Boolean);
        if (list.length < 8) {
            items.forEach(it => { if (list.length < 8 && list.indexOf(it) === -1) list.push(it); });
        }
    }
    const chip = it => `<button type="button" data-code="${it.code}" class="badge ${(ASSIGNMENT_MAP[it.code] || {}).badgeClass || 'badge-off'}"`
        + (it.title ? ` title="${escapeHtml(it.title)}"` : '') + `>${escapeHtml(it.label)}</button>`;
    const offCode = cellEditTarget.group === 'cooking' ? 'cook_off' : 'off';
    modal.querySelector('#cell-edit-chips').innerHTML =
        `<button type="button" data-code="${offCode}" class="badge badge-off" style="border:1px dashed #9ca3af">休み</button>`
        + (list.length ? list.map(chip).join('') : '<span class="text-sm text-gray-500">合う札がありません</span>')
        + (q ? '' : '<span class="text-xs text-gray-500 w-full">よく使う札だけ出しています。ほかの札は上の欄でさがせます。</span>');
}

function closeCellEditor() {
    const modal = document.getElementById('cell-edit-modal');
    if (modal) modal.classList.add('hidden');
    cellEditTarget = null;
}

function applyLocalBreak(dateStr, staffId, breakStart) {
    const row = currentCellRow(dateStr, staffId);
    if (!row) return;
    pendingBreaks[editKey(dateStr, staffId)] = breakStart || '';
    if (breakStart) {
        row.break_start = breakStart;
        row.break_manual = true;
    } else {
        row.break_manual = false;
    }
    renderCalendar(currentShiftData, currentYear, currentMonth);
    updatePendingBadge();
    setEditStatus(breakStart ? `休憩を${breakStart}にしました（保存を押すと確定します）`
                             : '休憩を自動に戻しました（保存を押すと確定します）', 'ok');
}

function applyCellTime() {
    if (!cellEditTarget) return;
    const target = cellEditTarget;
    const modal = document.getElementById('cell-edit-modal');
    const start = modal.querySelector('#cell-edit-start').value;
    const end = modal.querySelector('#cell-edit-end').value;
    const breakMin = Number(modal.querySelector('#cell-edit-breakmin').value || 0);
    const toMin = t => { const p = t.split(':'); return Number(p[0]) * 60 + Number(p[1]); };
    if (toMin(end) <= toMin(start)) { setEditStatus('終わりの時刻は始まりより後にしてください', 'error'); return; }
    fetchWithCsrf('/api/work-times/find-or-create', {
        method: 'POST',
        body: JSON.stringify({ start_time: start, end_time: end, break_minutes: breakMin }),
    })
        .then(r => r.json().then(j => ({ ok: r.ok, j: j })))
        .then(res => {
            if (!res.ok) throw new Error(res.j.error || '時間を入れられませんでした');
            const slot = res.j;
            ASSIGNMENT_MAP[slot.code] = {
                label: escapeHtml(slot.display_label), badgeClass: 'badge-care-time',
                title: escapeHtml(slot.detail_text || slot.display_label),
            };
            const pal = currentShiftData.palette = currentShiftData.palette || {};
            pal.care = pal.care || [];
            if (!pal.care.some(it => it.code === slot.code)) {
                pal.care.push({ code: slot.code, label: slot.display_label, title: slot.detail_text });
            }
            if (slot.counts) {
                currentShiftData.care_counts = currentShiftData.care_counts || {};
                currentShiftData.care_counts[slot.code] = slot.counts;
            }
            applyLocalEdit(target.date, target.staffId, slot.code);
            delete pendingBreaks[editKey(target.date, target.staffId)];
            updatePendingBadge();
            setEditStatus(`${slot.display_label} を入れました（保存を押すと確定します）`, 'ok');
            closeCellEditor();
        })
        .catch(err => setEditStatus(err.message, 'error'));
}
