(function () {
  'use strict';
  var form = document.getElementById('review-form');
  if (!form || !window.fetch) return;
  var status = document.getElementById('draft-status');
  var login = document.getElementById('draft-login');
  var timer = null, pending = null, dirty = false, paused = false, composing = false;
  var submitting = false, refreshingSession = false, lockedButtons = [];
  var lastCarryEdit = new WeakMap(), editSequence = 0;
  function field(name) { return form.elements.namedItem(name); }
  function canonicalURL() {
    if (!field('draft_id').value || !window.history.replaceState) return;
    var url = '/drafts/' + encodeURIComponent(field('draft_id').value);
    if (window.location.pathname + window.location.search !== url) window.history.replaceState(null, '', url);
  }
  canonicalURL();
  function message(text, failed) {
    status.textContent = text;
    status.className = failed ? 'alert alert-error' : 'muted';
    if (failed && window.pointbookReviewFeedback) window.pointbookReviewFeedback.show(text, document.getElementById('draft-save'));
  }
  function userError(text, needsLogin) {
    var err = new Error(text);
    err.userMessage = true;
    err.needsLogin = !!needsLogin;
    return err;
  }
  function compactForm(data) {
    // 짧은 칸이 많을 때는 URL 인코딩이 훨씬 가볍다. UTF-16 한 단위의 최악 비용은
    // UTF-8 3바이트 × %XX 3자다. 2Mi 단위까지는 구분자를 포함해도 서버 20MiB 안이다.
    if (!window.URLSearchParams || !document.getElementById('rows').classList.contains('large-list')) return false;
    var units = 0;
    data.forEach(function (value, key) { units += key.length + value.length + 2; });
    return units <= 2 * 1024 * 1024;
  }
  function reflectSavedRows(updates, sent, sentAt) {
    if (!updates) return '';
    var snapshot = Object.fromEntries(sent);
    var positions = new Map();
    sent.forEach(function (value, name) {
      if (name.indexOf('row_id_') === 0) positions.set(value, name.slice(7));
    });
    var reason = '', changed = false;
    form.querySelectorAll('#rows tbody tr').forEach(function (row) {
      var id = row.getAttribute('data-row-id');
      if (!Object.prototype.hasOwnProperty.call(updates, id)) return;
      var controls = {};
      row.querySelectorAll('[data-field]').forEach(function (input) {
        controls[input.getAttribute('data-field')] = input;
      });
      var index = positions.get(id);
      if (index === undefined) return;
      function editedField(key) {
        return controls[key] && snapshot[key + '_' + index] !== controls[key].value;
      }
      var retargeted = ['point_no', 'personal_no', 'name', 'account_type'].some(editedField);
      var reentered = (lastCarryEdit.get(controls.carry) || 0) > sentAt;
      var patch = updates[id];
      // 다른 칸을 편집하거나 앞 행을 삭제해도 서버가 지운 이전 이월을 되살리지 않는다.
      Object.keys(patch).forEach(function (key) {
        if (key === 'reason' || !controls[key] || editedField(key)) return;
        if (key === 'carry' ? reentered : retargeted) return;
        controls[key].value = patch[key];
        changed = true;
      });
      if (patch.profile_review || patch.link_state) {
        row.querySelectorAll('.profile-choice').forEach(function (button) { button.disabled = true; });
      }
      if (patch.reason && !reentered && !controls.carry.value) {
        reason = patch.reason;
        var state = row.querySelector('.carry-reference');
        state.textContent = reason;
        controls.carry.removeAttribute('data-previous-total');
        row.querySelector('.use-previous-carry').disabled = true;
      }
      if (window.pointbookReviewInputs) window.pointbookReviewInputs.refreshCarry(controls.carry);
    });
    if (changed) {
      window.pointbookReviewFeedback.changed();
      if (window.pointbookReviewInputs) window.pointbookReviewInputs.summary();
    }
    return reason;
  }
  function save(fork) {
    if (pending) return pending.then(function () { return save(fork); });
    window.clearTimeout(timer);
    var data = new FormData(form);
    var sentAt = editSequence;
    if (fork) data.set('fork', 'yes');
    dirty = false;
    message('서버 초안 저장 중…', false);
    var body = compactForm(data) ? new URLSearchParams(data) : data;
    pending = fetch('/drafts/save', {method: 'POST', body: body, credentials: 'same-origin', headers: {'X-CSRF-Token': field('csrf_token').value}})
      .then(function (response) {
        if (response.redirected || response.status === 401 || response.status === 403) {
          login.hidden = false;
          paused = true;
          throw userError('로그인이 만료되었습니다. 이 화면을 유지한 채 새 탭에서 로그인하고 지금 저장을 누르세요.', true);
        }
        return response.json().then(function (value) {
          if (!response.ok) {
            if (response.status === 409 || response.status === 410) paused = true;
            throw userError(value.error || '초안을 저장하지 못했습니다.', false);
          }
          ['draft_id', 'draft_version', 'request_key'].forEach(function (name) { field(name).value = value[name]; });
          canonicalURL();
          login.hidden = true;
          var reason = reflectSavedRows(value.row_updates, data, sentAt);
          message('서버 초안 저장 완료 · ' + new Date(value.draft_saved_at).toLocaleTimeString() + (dirty ? ' · 추가 입력 저장 대기' : '') + (reason ? ' · ' + reason : ''), false);
          if (window.pointbookReviewFeedback) window.pointbookReviewFeedback.clearFor(document.getElementById('draft-save'));
          return value;
        });
      }).catch(function (error) {
        dirty = true;
        paused = true;
        var text = (error && error.userMessage)
          ? error.message
          : '연결이 끊겨 저장하지 못했습니다. 입력은 이 화면에 남아 있습니다.';
        message(text, true);
        throw error;
      }).finally(function () {
        pending = null;
        if (dirty && !paused && !submitting) schedule();
      });
    return pending;
  }
  function schedule() {
    window.clearTimeout(timer);
    if (!paused && !composing && !submitting && !refreshingSession) timer = window.setTimeout(function () { save(false).catch(function () {}); }, 800);
  }
  function edited(event) {
    if (!event.target.name || event.target.type === 'hidden' || event.target.getAttribute('data-field') === 'link_person') return;
    if (event.type === 'input' && event.target.getAttribute('data-field') === 'carry') {
      lastCarryEdit.set(event.target, ++editSequence);
    }
    dirty = true;
    if (!paused) message('입력 변경 · 저장 대기', false);
    schedule();
  }
  form.addEventListener('input', edited);
  form.addEventListener('change', edited);
  form.addEventListener('compositionstart', function () { composing = true; window.clearTimeout(timer); });
  form.addEventListener('compositionend', function () { composing = false; dirty = true; schedule(); });
  document.getElementById('rows').addEventListener('click', function (event) {
    if (event.target.classList.contains('row-del')) { dirty = true; schedule(); }
  });
  document.getElementById('add-row').addEventListener('click', function () { dirty = true; schedule(); });
  function setSubmittingButtons(disabled, isConfirm) {
    // inert는 폼 값과 기존 disabled 상태를 바꾸지 않고 키보드·터치 입력을 함께 막는다.
    form.inert = disabled;
    form.setAttribute('aria-busy', String(disabled));
    if (disabled) lockedButtons = Array.from(form.querySelectorAll('button:not(:disabled)'));
    lockedButtons.forEach(function (button) { button.disabled = disabled; });
    if (!disabled) lockedButtons = [];
    var confirmButton = form.querySelector('.confirm-monthly');
    if (confirmButton) {
      if (disabled && isConfirm) confirmButton.textContent = '확정 중…';
      else if (!disabled) {
        confirmButton.disabled = !field('review_token').value;
        confirmButton.textContent = '확정 · 동기화';
        if (window.pointbookReviewInputs) window.pointbookReviewInputs.summary();
      }
    }
  }
  function approval() {
    // 검수 서명과 달리 이월·경고 동의까지 포함한다. 저장 응답의 버전만 달라질 수 있다.
    return JSON.stringify(Array.from(new FormData(form)).filter(function (pair) {
      return pair[0] !== 'draft_version';
    }));
  }
  function manual(fork) {
    if (submitting || refreshingSession) return;
    if (fork && !window.confirm('현재 화면의 입력으로 별도 초안을 만들까요? 기존 서버 초안은 보존됩니다.')) return;
    refreshingSession = true;
    window.clearTimeout(timer);
    fetch('/drafts/session', {credentials: 'same-origin', cache: 'no-store'}).then(function (response) {
      if (response.redirected || !response.ok) throw userError('새 탭에서 다시 로그인한 뒤 저장하세요.', true);
      return response.json();
    }).then(function (value) {
      field('csrf_token').value = value.csrf_token;
      paused = false;
      return save(fork);
    }).catch(function (error) {
      paused = true;
      if (error && error.needsLogin) login.hidden = false;
      var text = (error && error.userMessage)
        ? error.message
        : '연결이 끊겨 저장하지 못했습니다. 입력은 이 화면에 남아 있습니다.';
      message(text, true);
    }).finally(function () { refreshingSession = false; if (dirty) schedule(); });
  }
  document.getElementById('draft-save').addEventListener('click', function () { manual(false); });
  document.getElementById('draft-fork').addEventListener('click', function () { manual(true); });
  window.addEventListener('beforeunload', function (event) {
    if (!submitting && (dirty || pending || refreshingSession)) { event.preventDefault(); event.returnValue = ''; }
  });
  window.addEventListener('pageshow', function (event) {
    if (event.persisted && submitting) {
      submitting = false;
      setSubmittingButtons(false, false);
    }
  });
  window.pointbookDraft = {
    markDirty: function () {
      dirty = true;
      if (!paused) message('선택 변경 · 저장 대기', false);
      schedule();
    },
    isPaused: function () { return paused; },
    submit: function (button) {
      if (submitting) return;
      if (refreshingSession || composing) { message('저장이나 글자 입력을 마친 뒤 다시 진행하세요.', true); return; }
      if (paused) { message('저장 충돌이나 로그인 만료를 해결한 뒤 진행하세요. 입력은 보존되어 있습니다.', true); return; }
      var previousAction = form.querySelector('input[data-submit-action]');
      if (previousAction) previousAction.remove();
      submitting = true;
      window.clearTimeout(timer);
      var targetAction = button && button.getAttribute('formaction') || '/monthly/confirm';
      var isConfirm = targetAction === '/monthly/confirm';
      var compare = isConfirm || targetAction === '/monthly/choose';
      var approved = compare ? approval() : '';
      setSubmittingButtons(true, isConfirm);
      // 재검수와 연결은 같은 요청에서 초안을 저장한다. 먼저 보낸 저장의 버전만 기다린다.
      var syncDraft = Promise.resolve(pending).then(function () { return isConfirm && dirty ? save(false) : null; });
      syncDraft.then(function () {
        if (compare && approved !== approval()) {
          submitting = false;
          setSubmittingButtons(false, false);
          dirty = true;
          window.pointbookReviewFeedback.changed();
          message(isConfirm ? '승인 후 입력이 변경되어 확정하지 않았습니다. 다시 검수하세요.' : '비교할 정보가 변경되었습니다. 다시 검수한 뒤 선택하세요.', true);
          schedule();
          return;
        }
        form.action = targetAction;
        // form.submit()은 클릭한 버튼의 name/value를 전송하지 않는다.
        if (button && button.name) {
          var actionField = document.createElement('input');
          actionField.type = 'hidden'; actionField.name = button.name; actionField.value = button.value;
          actionField.setAttribute('data-submit-action', 'yes'); form.appendChild(actionField);
        }
        if (window.pointbookReviewView) window.pointbookReviewView.capture(button);
        form.enctype = compactForm(new FormData(form)) ? 'application/x-www-form-urlencoded' : 'multipart/form-data';
        form.submit();
      }).catch(function () {
        submitting = false;
        setSubmittingButtons(false, false);
      });
    }
  };
})();
