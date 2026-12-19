(function () {
  'use strict';
  var toolbar = document.getElementById('profile-batch');
  if (!toolbar) return;
  var form = document.getElementById('review-form');
  var table = document.getElementById('rows');
  var collect = document.getElementById('collect-choices');
  var apply = document.getElementById('apply-choices');
  var discard = document.getElementById('discard-choices');
  var count = document.getElementById('choice-count');
  var selector = 'input[name^="pending_choice_"]';
  toolbar.hidden = false;

  function display(group) {
    var staged = group.querySelector(selector);
    group.querySelectorAll('.profile-choice').forEach(function (button) {
      var selected = staged ? button.value.split(':')[2] === staged.value : button.dataset.original === 'yes';
      button.setAttribute('aria-pressed', String(selected));
      button.classList.toggle('is-selected', selected);
      button.classList.toggle('is-staged', selected && !!staged);
    });
  }
  function update(changed) {
    var total = table.querySelectorAll(selector).length;
    apply.hidden = discard.hidden = !collect.checked;
    apply.disabled = discard.disabled = !total;
    count.textContent = collect.checked ? '검수 전 선택 ' + total + '건' : '항목별로 바로 검수합니다.';
    if (changed) {
      window.pointbookReviewFeedback.changed();
      if (window.pointbookDraft) window.pointbookDraft.markDirty();
    }
  }
  function clear(root) {
    var fields = root.querySelectorAll(selector);
    fields.forEach(function (input) {
      var group = input.closest('.profile-choices');
      input.remove();
      display(group);
    });
    if (fields.length) update(true);
  }
  table.querySelectorAll('.profile-choice').forEach(function (button) {
    button.dataset.original = button.classList.contains('is-selected') ? 'yes' : 'no';
  });
  table.querySelectorAll(selector).forEach(function (input) { display(input.closest('.profile-choices')); });
  collect.addEventListener('change', function () {
    if (!collect.checked && table.querySelector(selector)) {
      if (window.confirm('아직 검수하지 않은 선택을 취소할까요?')) clear(table);
      else collect.checked = true;
    }
    update(false);
  });
  discard.addEventListener('click', function () { clear(table); });
  table.addEventListener('click', function (event) {
    var button = event.target.closest('button');
    if (!button) return;
    if (button.classList.contains('row-del')) { update(false); return; }
    if (!collect.checked || button.name !== 'profile_choice' || button.disabled) return;
    event.preventDefault();
    var group = button.closest('.profile-choices');
    var parts = button.value.split(':');
    var input = group.querySelector(selector);
    if (input && input.value === parts[2]) input.remove();
    else {
      if (!input) {
        input = document.createElement('input');
        input.type = 'hidden';
        input.name = 'pending_choice_' + parts[0] + ':' + parts[1];
        group.appendChild(input);
      }
      input.value = parts[2];
    }
    display(group);
    update(true);
  });
  table.addEventListener('input', function (event) {
    var field = event.target.dataset.field;
    if (['name', 'personal_no', 'point_no', 'team', 'grade', 'account_type'].indexOf(field) >= 0) {
      clear(event.target.closest('tr'));
    }
  });
  update(false);
}());
