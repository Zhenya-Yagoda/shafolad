/* Допоміжна оцінка образу Gemini у вікні «Оцінити образ». Після відкриття вікна чи збереження власної оцінки стан
   запитується із сервера (eval_lookup, без звернення до Gemini); порівнянна пара показується одразу. Готову
   відповідь без пари (cached) кнопка «Показати оцінку ШІ» запитує без галочки згоди, передаючи consent=1.
   Новий запит - лише кнопкою після згоди, а після failed / unknown - з підтвердженням повтору. Повторних запитів
   скрипт сам не робить; кнопка блокується на час запиту, а сервер окремо відхиляє незавершену спробу. */
(function () {
  "use strict";
  var dialog = document.getElementById("rating-dialog");
  var box = dialog && dialog.querySelector("[data-ai-eval]");
  if (!box) return;
  var form = dialog.querySelector("[data-rating-form]");
  var q = function (s) { return box.querySelector(s); };
  var status = q("[data-ai-status]"), reqBtn = q("[data-ai-request]"), refreshBtn = q("[data-ai-refresh]");
  var token = "", state = "none", busy = false;

  function say(text, kind) { status.className = "sl-analyze-status mt-2" + (kind ? " is-" + kind : ""); status.textContent = text || ""; }
  function stars(n) { var s = ""; for (var k = 1; k <= 5; k++) s += k <= n ? "★" : "☆"; return s; }
  function cell(value, emptyText) {
    var td = document.createElement("td");
    if (value == null) { td.textContent = emptyText; td.className = "text-muted small"; return td; }
    var v = document.createElement("span"); v.setAttribute("aria-hidden", "true"); v.textContent = stars(value);
    var h = document.createElement("span"); h.className = "visually-hidden"; h.textContent = value + " з 5";
    td.append(v, h);
    return td;
  }
  function post(url, extra) {
    var body = new FormData();
    body.append("csrfmiddlewaretoken", form.elements.csrfmiddlewaretoken.value);
    body.append("token", token);
    Object.keys(extra || {}).forEach(function (k) { body.append(k, extra[k]); });
    return fetch(url, {method: "POST", body: body, credentials: "same-origin", headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { return r.json(); });
  }
  function reset() {
    ["[data-ai-result]", "[data-ai-consent]", "[data-ai-retry]"].forEach(function (s) { q(s).hidden = true; });
    reqBtn.hidden = refreshBtn.hidden = true;
    q("[data-ai-consent-box]").checked = q("[data-ai-retry-box]").checked = false;
    say("");
  }
  function render(rows) {
    var body = q("[data-ai-rows]");
    body.textContent = "";
    rows.forEach(function (r) {
      var tr = document.createElement("tr");
      var th = document.createElement("th"); th.scope = "row"; th.className = "fw-normal"; th.textContent = r.label;
      if (r.reason) { var why = document.createElement("span"); why.className = "sl-ai-reason"; why.textContent = "ШІ: " + r.reason; th.append(why); }
      tr.append(th, cell(r.user, "не оцінено"), cell(r.ai, "немає даних"));
      body.append(tr);
    });
  }
  function show(res) {
    reset();
    state = res.state || "none";
    q("[data-ai-need-rating]").hidden = res.rated !== false;
    if (res.rated === false) return;
    if (state === "done") {
      render(res.rows || []);
      q("[data-ai-result]").hidden = false;
      if (res.assessable === false) say("ШІ повідомив, що даних недостатньо для загальної оцінки.", "");
      return;
    }
    var retry = state === "failed" || state === "unknown";
    var cached = state === "cached";
    q("[data-ai-consent]").hidden = cached || state === "pending";
    q("[data-ai-retry]").hidden = !retry;
    if (res.used != null) q("[data-ai-usage]").textContent = "Запитів оцінки ШІ сьогодні: " + res.used + " з " + res.limit + ".";
    reqBtn.hidden = state === "pending";
    q("[data-ai-request-label]").textContent = cached ? "Показати оцінку ШІ" : retry ? "Спробувати ще раз" : "Попросити ШІ оцінити";
    refreshBtn.hidden = !(state === "pending" || state === "unknown");
    if (res.error || res.message) say(res.error || res.message, "error");
    if (state === "pending") say("Оцінка вже готується. Зачекайте й перевірте ще раз.", "busy");
  }
  function lookup() {
    if (!token) return;
    reset();
    say("Перевіряємо…", "busy");
    post(box.dataset.lookupUrl).then(function (res) {
      if (!res.ok) { say(res.message, "error"); return; }
      show(res);
    }).catch(function () { say("Не вдалося перевірити стан оцінки ШІ.", "error"); });
  }
  function opened(e) {
    token = e.detail.token || "";
    var rated = !!(e.detail.button && e.detail.button.dataset.ratingId);
    reset();
    q("[data-ai-need-rating]").hidden = rated;
    if (rated) lookup();
  }
  dialog.addEventListener("rating:open", opened);
  dialog.addEventListener("rating:saved", opened);

  reqBtn.addEventListener("click", function () {
    if (busy) return;
    var cached = state === "cached";
    if (!cached && !q("[data-ai-consent-box]").checked) { say("Підтвердьте передачу фото й характеристик речей у Google.", "error"); return; }
    var retry = state === "failed" || state === "unknown";
    if (retry && !q("[data-ai-retry-box]").checked) { say("Підтвердьте повторну спробу: це новий платний запит.", "error"); return; }
    busy = true; reqBtn.disabled = true;
    say(cached ? "Завантажуємо…" : "ШІ оцінює образ…", "busy");
    post(box.dataset.requestUrl, {consent: cached || q("[data-ai-consent-box]").checked ? "1" : "",
                                  confirm_retry: retry ? "1" : ""}).then(function (res) {
      if (res.ok) { res.rated = true; show(res); return; }
      res.rated = true;
      show(res);
    }).catch(function () {
      say("Сервіс не відповів вчасно. Зачекайте хвилину й натисніть «Перевірити ще раз».", "error");
      refreshBtn.hidden = false;
    }).then(function () { busy = false; reqBtn.disabled = false; });
  });
  refreshBtn.addEventListener("click", lookup);
})();
