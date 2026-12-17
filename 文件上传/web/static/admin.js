(function () {
  "use strict";

  Array.prototype.forEach.call(document.querySelectorAll("form[data-confirm]"), function (form) {
    form.addEventListener("submit", function (event) {
      if (!window.confirm(form.getAttribute("data-confirm"))) {
        event.preventDefault();
      }
    });
  });

  Array.prototype.forEach.call(document.querySelectorAll("form.js-reset"), function (form) {
    form.addEventListener("submit", function (event) {
      var pwd = window.prompt("请输入新密码（长度不限，不能为空）");
      if (!pwd) {
        event.preventDefault();
        return;
      }
      form.querySelector('input[name="password"]').value = pwd;
    });
  });
})();
