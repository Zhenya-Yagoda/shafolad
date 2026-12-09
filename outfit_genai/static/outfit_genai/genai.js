/* Генеративна візуалізація образу у вікні. Під час відкриття стан запитується із сервера (lookup, без звернення
   до Gemini); готове зображення показується без нової генерації. Нова генерація - лише кнопкою після згоди, а після
   failed / unknown - з окремим підтвердженням повтору. Повторних запитів скрипт сам не робить; кнопка блокується
   на час запиту, а сервер окремо відхиляє запит, поки попередня спроба не завершена. */
(function () {
  "use strict";
  var dialog = document.getElementById("genai-dialog");
  if (!dialog || typeof dialog.showModal !== "function") return;
  var form = dialog.querySelector("[data-genai-form]");
  var q = function (s) { return dialog.querySelector(s); };
  var status = q("[data-genai-status]"), genBtn = q("[data-genai-generate]"), refreshBtn = q("[data-genai-refresh]");
  var token = null, state = "none", busy = false;

  function say(text, kind) { status.className = "sl-analyze-status mt-2" + (kind ? " is-" + kind : ""); status.textContent = text || ""; }
  function post(url, extra) {
    var body = new FormData();
    body.append("csrfmiddlewaretoken", form.elements.csrfmiddlewaretoken.value);
    body.append("token", token);
    Object.keys(extra || {}).forEach(function (k) { body.append(k, extra[k]); });
    return fetch(url, {method: "POST", body: body, credentials: "same-origin", headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { return r.json(); });
  }
  function show(res) {
    state = res.state || "none";
    var done = state === "done" && res.image_url;
    q("[data-genai-result]").hidden = !done;
    if (done) {
      q("[data-genai-img]").src = res.image_url;
      var note = res.created ? "Нове зображення збережено." : "Збережене зображення: повторна генерація не потрібна.";
      if (res.jewellery && res.jewellery.length) {
        note += " Дрібні прикраси (" + res.jewellery.join(", ").toLowerCase() + ") модель могла не показати: " +
          "це обмеження візуалізації, склад образу не змінюється.";
      }
      q("[data-genai-note]").textContent = note;
    }
    var canGenerate = !done && state !== "pending";
    q("[data-genai-consent]").hidden = !canGenerate;
    q("[data-genai-retry]").hidden = !(state === "failed" || state === "unknown");
    if (res.used != null) q("[data-genai-usage]").textContent = "Нових зображень сьогодні: " + res.used + " з " + res.limit + ".";
    genBtn.hidden = !canGenerate;
    q("[data-genai-generate-label]").textContent = state === "failed" || state === "unknown" ? "Спробувати ще раз" : "Згенерувати";
    refreshBtn.hidden = state !== "pending";
    if (state === "pending") say("Зображення вже створюється. Зачекайте й натисніть «Перевірити ще раз».", "busy");
    else if (state === "failed" || state === "unknown") say(res.error || res.message || "Попередня спроба не вдалася.", "error");
    else if (!done) say("");
  }
  function lookup() {
    say("Перевіряємо збережені зображення…", "busy");
    return post(dialog.dataset.lookupUrl).then(function (res) {
      if (!res.ok) { say(res.message, "error"); genBtn.hidden = true; q("[data-genai-consent]").hidden = true; return; }
      show(res); if (res.state === "none" || res.state === "done") say("");
    }).catch(function () { say("Не вдалося перевірити стан. Спробуйте ще раз.", "error"); });
  }

  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-genai-open]");
    if (!btn) return;
    token = btn.dataset.token;
    q("[data-genai-consent-box]").checked = false; q("[data-genai-retry-box]").checked = false;
    q("[data-genai-result]").hidden = true; genBtn.hidden = true; refreshBtn.hidden = true;
    q("[data-genai-consent]").hidden = true;
    dialog.showModal();
    lookup();
  });
  q("[data-genai-close]").addEventListener("click", function () { dialog.close(); });
  refreshBtn.addEventListener("click", lookup);
  genBtn.addEventListener("click", function () {
    if (busy) return;
    if (!q("[data-genai-consent-box]").checked) { say("Підтвердьте передачу фото речей у Google.", "error"); return; }
    var retry = state === "failed" || state === "unknown";
    if (retry && !q("[data-genai-retry-box]").checked) { say("Підтвердьте повторну спробу: вона зарахується до денного ліміту.", "error"); return; }
    busy = true; genBtn.disabled = true;
    say("Створюємо зображення… Це може тривати до хвилини. Не закривайте вікно.", "busy");
    post(dialog.dataset.generateUrl, {consent: "1", confirm_retry: retry ? "1" : "0"}).then(function (res) {
      if (res.ok) { show(res); say(""); return; }
      show({state: res.state, error: res.message, used: res.used, limit: res.limit});
      say(res.message, "error");
    }).catch(function () {
      say("Сервіс не відповів вчасно. Зачекайте хвилину й натисніть «Перевірити ще раз».", "error");
      refreshBtn.hidden = false; genBtn.hidden = true;
    }).finally(function () { busy = false; genBtn.disabled = false; });
  });
})();
