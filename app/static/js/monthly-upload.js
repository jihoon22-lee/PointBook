(function () {
  'use strict';
  var form = document.getElementById('monthly-upload');
  if (!form) return;
  var month = form.querySelector('[name="month"]');
  month.addEventListener('change', function () {
    document.getElementById('request-template-link').href = '/monthly/template.xlsx?month=' + encodeURIComponent(month.value);
  });
  var submitButtons = form.querySelectorAll('button[type="submit"]');
  var originalLabels = Array.prototype.map.call(submitButtons, function (btn) { return btn.textContent; });
  form.addEventListener('submit', function (event) {
    var button = event.submitter || submitButtons[0];
    for (var i = 0; i < submitButtons.length; i++) submitButtons[i].disabled = true;
    if (button) button.textContent = '검수 목록 준비 중…';
    document.getElementById('upload-status').textContent = '처리 중입니다. 사진 인식은 1~4분 걸릴 수 있습니다. 완료될 때까지 이 화면을 닫지 마세요.';
  });
  window.addEventListener('pageshow', function (event) {
    if (!event.persisted) return;
    for (var i = 0; i < submitButtons.length; i++) {
      submitButtons[i].disabled = false;
      submitButtons[i].textContent = originalLabels[i];
    }
  });
})();
