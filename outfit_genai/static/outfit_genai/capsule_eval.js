/* Оцінка ШІ ще не збереженої капсули (конструктор). Сторінку результату не можна відкрити знову GET-запитом,
   тому форма з data-cai-ajax надсилається fetch-запитом, а отриманий HTML-фрагмент замінює блок
   [data-capsule-ai-eval]. Згоду перевіряють браузер (required) і сервер. Кнопка вимикається на час запиту, щоб
   уникнути повторного надсилання; після помилки HTTP чи відповіді без фрагмента вона знову доступна.
   Без JavaScript форма надсилається звичайним POST. */
(function () {
  "use strict";

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form.matches || !form.matches("form[data-cai-ajax]") || !window.fetch) return;
    event.preventDefault();
    var box = form.closest("[data-capsule-ai-eval]");
    var button = form.querySelector("button[type=submit]");
    if (!box || !button || button.disabled) return;
    var label = button.innerHTML;
    button.disabled = true;
    button.textContent = "Оцінка готується…";
    var status = document.createElement("p");
    status.className = "sl-analyze-status is-busy mt-0 mb-0";       // як у вікні оцінки образу
    status.setAttribute("role", "status");
    status.textContent = "Оцінка готується: запит до Google Gemini може тривати до хвилини.";
    form.appendChild(status);
    fetch(form.action, {method: "POST", body: new FormData(form), credentials: "same-origin",
                        cache: "no-store", headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.text(); })
      .then(function (html) {
        var tpl = document.createElement("template");
        tpl.innerHTML = html.trim();
        var fresh = tpl.content.querySelector("[data-capsule-ai-eval]");
        if (!fresh) throw new Error("fragment");
        box.replaceWith(fresh);
      })
      .catch(function () {
        button.disabled = false;
        button.innerHTML = label;
        status.className = "sl-analyze-status is-error mt-0 mb-0";
        status.textContent = "Не вдалося виконати запит: результат формування міг стати недоступним або зник " +
          "зв'язок. Сформуйте капсулу знову або спробуйте пізніше.";
      });
  });
})();
