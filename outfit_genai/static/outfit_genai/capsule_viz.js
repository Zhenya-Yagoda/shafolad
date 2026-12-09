/* ШІ-візуалізація капсули: стан із сервера (capsule_state, без звернень до Gemini), вибір комплектів,
   черга генерації, зупинка, колаж і перегляд.
   Вибір у вікні (chosen) визначає чергу генерації, а позначки «У колажі» в перегляді (collagePick) -
   склад колажу; ці вибори незалежні. Запити до Gemini надсилаються лише після згоди й натискання
   «Почати», а кожний наступний - лише після відповіді на попередній. «Зупинити» або закриття вікна
   припиняє надсилання наступних запитів; запит, що вже виконується, не скасовується. Фонової черги
   немає: решту можна догенерувати під час наступного відкриття вікна, а готові зображення повторно
   не генеруються. */
(function () {
  "use strict";
  var root = document.querySelector("[data-capviz]");
  var dialog = document.getElementById("capviz-dialog");
  if (!root || !dialog || typeof dialog.showModal !== "function") return;
  var form = dialog.querySelector("[data-capviz-form]");
  var zoom = document.getElementById("capviz-zoom");
  var $ = function (s, el) { return (el || root).querySelector(s); };
  var d = function (s) { return dialog.querySelector(s); };

  var state = null;            // відповідь сервера (комплекти, ліміт, колаж)
  var chosen = {};             // id комплекту -> true (вибір для генерації у вікні)
  var collagePick = [];        // id комплектів для колажу (перегляд)
  var current = 0;             // індекс у переліку готових зображень
  var running = false, stopRequested = false;
  var NEEDS = {none: true, failed: true, unknown: true};

  function csrf() { return form.elements.csrfmiddlewaretoken.value; }
  function post(url, data) {
    var body = new FormData();
    body.append("csrfmiddlewaretoken", csrf());
    Object.keys(data).forEach(function (k) { body.append(k, data[k]); });
    return fetch(url, {method: "POST", body: body, credentials: "same-origin", headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { return r.json().catch(function () { return {ok: false, message: "Сервер повернув некоректну відповідь."}; }); });
  }
  function load() {
    return fetch(root.dataset.stateUrl, {credentials: "same-origin", headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res.ok) throw new Error(res.message || "Не вдалося отримати стан візуалізації.");
        state = res;
        $("[data-capviz-error]").hidden = true;
        return res;
      });
  }
  function fail(message) { var el = $("[data-capviz-error]"); el.textContent = message; el.hidden = false; }
  function kitById(id) { return state.kits.filter(function (k) { return k.id === id; })[0]; }
  function ready() { return state.kits.filter(function (k) { return k.status === "done"; }); }
  function plural(n, one, few, many) {
    var m10 = n % 10, m100 = n % 100;
    return m10 === 1 && m100 !== 11 ? one : (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14) ? few : many);
  }

  // ------------------------------------------------------------------ перегляд по одному й колаж
  function renderViewer() {
    var done = ready();
    $("[data-capviz-empty]").hidden = done.length > 0;
    $("[data-capviz-viewer]").hidden = done.length === 0;
    if (!done.length) return;
    if (state.collage && !collagePick.length) collagePick = state.collage.selection.slice();
    collagePick = collagePick.filter(function (id) { var k = kitById(id); return k && k.status === "done"; });
    current = Math.min(current, done.length - 1);
    var k = done[current];
    var img = $("[data-capviz-img]");
    img.src = k.image_url;
    img.alt = "ШІ-зображення: образ " + k.outfit + ", комплект " + k.kit;
    $("[data-capviz-caption]").textContent = "Образ " + k.outfit + " · Комплект " + k.kit;
    $("[data-capviz-counter]").textContent = (current + 1) + " з " + done.length;
    $("[data-capviz-label]").textContent = k.label;
    var items = $("[data-capviz-items]");
    items.innerHTML = "";
    k.items.forEach(function (it) {
      var li = document.createElement("li");
      li.textContent = it.name + (it.color ? ", " + it.color.toLowerCase() : "") + " · " + roleLabel(it.role) +
        (it.removable ? " (знімний шар)" : "");
      items.appendChild(li);
    });
    var box = $("[data-capviz-in-collage]");
    box.checked = collagePick.indexOf(k.id) >= 0;
    box.disabled = !box.checked && collagePick.length >= state.collage_max;
    $("[data-capviz-prev]").disabled = done.length < 2;
    $("[data-capviz-next]").disabled = done.length < 2;
    $("[data-capviz-collage-hint]").textContent = "У колажі: " + collagePick.length + " з " + done.length +
      ". Колаж вміщує до " + state.collage_max + " комплектів; позначайте «У колажі» під зображеннями.";
    $("[data-capviz-recollage]").disabled = running || !collagePick.length;
    var c = state.collage;
    $("[data-capviz-collage]").hidden = !c;
    if (c) {
      $("[data-capviz-collage-img]").src = c.url + "?t=" + encodeURIComponent(c.updated_at);
      $("[data-capviz-stale]").hidden = !c.stale;
      $("[data-capviz-download]").href = c.url + "?download=1";
      var legend = $("[data-capviz-legend]");
      legend.innerHTML = "";
      c.panels.forEach(function (p) {
        var li = document.createElement("li");
        li.textContent = p.tag + " – Образ " + p.outfit + ", комплект " + p.kit_no + ": " + p.base + " · " + p.label;
        legend.appendChild(li);
      });
    }
  }
  var ROLES = {top: "верх", bottom: "низ", full_body: "суцільний одяг", mid: "середній шар", outer: "верхній одяг",
               shoes: "взуття", accessory: "аксесуар"};
  function roleLabel(role) { return ROLES[role] || role; }

  $("[data-capviz-prev]").addEventListener("click", function () { var n = ready().length; current = (current - 1 + n) % n; renderViewer(); });
  $("[data-capviz-next]").addEventListener("click", function () { current = (current + 1) % ready().length; renderViewer(); });
  $("[data-capviz-in-collage]").addEventListener("change", function (e) {
    var id = ready()[current].id, i = collagePick.indexOf(id);
    if (e.target.checked && i < 0) collagePick.push(id);
    if (!e.target.checked && i >= 0) collagePick.splice(i, 1);
    renderViewer();
  });
  function openZoom(src, alt) {
    var img = zoom.querySelector("[data-capviz-zoom-img]");
    img.src = src; img.alt = alt || "";
    zoom.showModal();
  }
  $("[data-capviz-zoom]").addEventListener("click", function () { var i = $("[data-capviz-img]"); openZoom(i.src, i.alt); });
  $("[data-capviz-collage-zoom]").addEventListener("click", function () { var i = $("[data-capviz-collage-img]"); openZoom(i.src, i.alt); });
  zoom.addEventListener("click", function (e) { if (e.target === zoom) zoom.close(); });

  function makeCollage(ids) {
    return post(root.dataset.collageUrl, {kits: ids.join(",")}).then(function (res) {
      if (!res.ok) throw new Error(res.message || "Не вдалося скласти колаж.");
      collagePick = res.selection.slice();
      return load();
    });
  }
  $("[data-capviz-recollage]").addEventListener("click", function () {
    var btn = this;
    btn.disabled = true;
    makeCollage(collagePick).then(renderViewer).catch(function (err) { fail(err.message); btn.disabled = false; });
  });

  // ------------------------------------------------------------------ вікно: вибір комплектів
  // Початковий вибір: перший комплект кожного образу, якщо він не unavailable.
  function defaultChoice() {
    chosen = {};
    var byOutfit = {};
    state.kits.forEach(function (k) { (byOutfit[k.outfit] = byOutfit[k.outfit] || []).push(k); });
    Object.keys(byOutfit).forEach(function (o) {
      var first = byOutfit[o][0];                      // один комплект - він; кілька - «Комплект 1»
      if (first.status !== "unavailable") chosen[first.id] = true;
    });
  }
  var BADGES = {done: ["готово", "is-done"], none: ["потрібен запит", ""], failed: ["попередня спроба не вдалася", "is-failed"],
                unknown: ["попередня спроба не вдалася", "is-failed"], pending: ["створюється", ""],
                unavailable: ["недоступно", "is-failed"]};
  function renderList() {
    var list = d("[data-capviz-list]");
    list.innerHTML = "";
    var group = null, outfit = null;
    state.kits.forEach(function (k) {
      if (k.outfit !== outfit) {
        outfit = k.outfit;
        group = document.createElement("div");
        group.className = "sl-capviz-group";
        var h = document.createElement("p");
        h.className = "small fw-semibold mb-1";
        h.textContent = "Образ " + k.outfit + ". " + k.base;
        group.appendChild(h);
        list.appendChild(group);
      }
      var row = document.createElement("div");
      row.className = "form-check mb-1";
      var id = "capviz-kit-" + k.id;
      var box = document.createElement("input");
      box.type = "checkbox"; box.className = "form-check-input"; box.id = id; box.value = k.id;
      box.checked = !!chosen[k.id];
      box.disabled = running || k.status === "unavailable" || k.status === "pending";
      box.addEventListener("change", function () { if (box.checked) chosen[k.id] = true; else delete chosen[k.id]; summary(); });
      var label = document.createElement("label");
      label.className = "form-check-label small"; label.htmlFor = id;
      label.textContent = "Комплект " + k.kit + " · " + k.label;
      var badge = document.createElement("span");
      var b = BADGES[k.status] || [k.status, ""];
      badge.className = "sl-capviz-badge " + b[1]; badge.textContent = b[0];
      label.appendChild(badge);
      if (k.problem) { var p = document.createElement("span"); p.className = "d-block text-muted"; p.textContent = k.problem; label.appendChild(p); }
      row.appendChild(box); row.appendChild(label);
      group.appendChild(row);
    });
    summary();
  }
  function selection() { return state.kits.filter(function (k) { return chosen[k.id]; }); }
  // Фактична черга з вибраних комплектів у порядку переліку: none, а failed / unknown - лише з підтвердженням
  // повтору; done і pending не надсилаються. Черга обрізається до залишку ліміту з останнього стану сервера.
  function plan() {
    var sel = selection();
    var readyKits = sel.filter(function (k) { return k.status === "done"; });
    var pending = sel.filter(function (k) { return k.status === "pending"; });
    var needs = sel.filter(function (k) { return NEEDS[k.status]; });
    var retry = needs.filter(function (k) { return k.status !== "none"; });
    var allowRetry = d("[data-capviz-retry-box]").checked;
    var wanted = needs.filter(function (k) { return k.status === "none" || allowRetry; });
    var queue = wanted.slice(0, state.remaining);
    return {sel: sel, ready: readyKits, pending: pending, needs: needs, retry: retry, queue: queue,
            overLimit: wanted.length - queue.length, skippedRetry: allowRetry ? 0 : retry.length};
  }
  function summary() {
    var p = plan();
    d("[data-capviz-summary]").textContent = p.sel.length
      ? "Вибрано комплектів: " + p.sel.length + ". Уже готові: " + p.ready.length + ". Нових запитів до Gemini: " +
        p.queue.length + ". Використано сьогодні: " + state.used + " з " + state.limit + " (залишок: " + state.remaining + ")."
      : "Виберіть хоча б один комплект.";
    var note = d("[data-capviz-limit-note]");
    var notes = [];
    if (p.skippedRetry) notes.push("Невдалі попередні спроби без підтвердження повтору: " + p.skippedRetry +
      ". Їх не включено до запитів; щоб повторити, позначте повторну спробу.");
    if (p.overLimit) notes.push("Через денний ліміт не ввійде до черги: " + p.overLimit + " " +
      plural(p.overLimit, "комплект", "комплекти", "комплектів") + ". Їх можна догенерувати пізніше.");
    if (p.pending.length) notes.push("Уже створюються: " + p.pending.length + ". Перевірте пізніше.");
    note.textContent = notes.join(" ");
    note.hidden = !notes.length;
    d("[data-capviz-consent]").hidden = !p.needs.length;
    d("[data-capviz-retry]").hidden = !p.retry.length;
    var needConsent = p.queue.length > 0;
    d("[data-capviz-start-label]").textContent = needConsent ? "Почати" : "Скласти колаж";
    d("[data-capviz-start]").disabled = running || !p.sel.length || (needConsent && !d("[data-capviz-consent-box]").checked) ||
      (!needConsent && !p.ready.length);
  }
  d("[data-capviz-consent-box]").addEventListener("change", summary);
  d("[data-capviz-retry-box]").addEventListener("change", summary);
  d("[data-capviz-all]").addEventListener("click", function () {
    state.kits.forEach(function (k) { if (k.status !== "unavailable" && k.status !== "pending") chosen[k.id] = true; });
    renderList();
  });
  d("[data-capviz-none]").addEventListener("click", function () { chosen = {}; renderList(); });

  // ------------------------------------------------------------------ вікно: черга генерації
  function step(name) {
    dialog.querySelectorAll("[data-capviz-step]").forEach(function (el) { el.hidden = el.dataset.capvizStep !== name; });
  }
  function log(text) { var li = document.createElement("li"); li.textContent = text; d("[data-capviz-log]").appendChild(li); }
  // Стан операції у вікні: running і collage - триває; done, partial, stopped і failed - підсумкові. Позначка, текст
  // і кнопка закриття відповідають фактичному результату.
  var STATUS = {
    running: ["Триває", "is-running"], collage: ["Складаю колаж", "is-running"], done: ["Готово", "is-done"],
    partial: ["Готово частково", "is-partial"], stopped: ["Зупинено", "is-stopped"], failed: ["Не вдалося", "is-failed"]
  };
  function setStatus(name, text) {
    var badge = d("[data-capviz-status]");
    badge.textContent = STATUS[name][0];
    badge.className = "sl-capviz-status " + STATUS[name][1];
    badge.hidden = false;
    if (text != null) d("[data-capviz-progress-text]").textContent = text;
    var finished = name !== "running" && name !== "collage";
    d("[data-capviz-running-hint]").hidden = finished;
    var close = d("[data-capviz-close]");
    var ready = state && state.kits.some(function (k) { return k.status === "done"; });
    close.textContent = finished && ready ? "Закрити й переглянути" : "Закрити";
    close.className = finished ? "btn btn-primary" : "btn btn-link";
  }
  function resetStatus() {
    d("[data-capviz-status]").hidden = true;
    d("[data-capviz-running-hint]").hidden = false;
    var close = d("[data-capviz-close]");
    close.textContent = "Закрити"; close.className = "btn btn-link";
  }
  function setRunning(on) {
    running = on;
    d("[data-capviz-stop]").hidden = !on;
    d("[data-capviz-start]").hidden = true;          // після запуску - лише «Зупинити», потім «Вибрати інші»
    d("[data-capviz-back]").hidden = on;
  }
  function chooseStep() {
    d("[data-capviz-back]").hidden = true;
    d("[data-capviz-start]").hidden = false;
    d("[data-capviz-consent-box]").checked = false;
    d("[data-capviz-retry-box]").checked = false;
    resetStatus();
    step("choose");
    renderList();
  }
  // Завершення черги. Без зупинки колаж складається автоматично з готових вибраних комплектів (до collage_max)
  // і замінює позначки «У колажі». Якщо зупинку запитано під час останнього запиту, черга вважається завершеною
  // й колаж теж складається. Жодного готового вибраного комплекту - стан failed; помилка колажу - partial.
  function finish(p, stopped, done, errors) {
    setRunning(false);
    if (stopped) {
      // Зупинка до завершення черги: колаж автоматично не складається, готові зображення збережено.
      return load().then(renderViewer).then(function () {
        setStatus("stopped", "Зупинено. Нових зображень: " + done + (errors ? ", помилок: " + errors : "") +
          ". Готові зображення збережено, решту можна догенерувати пізніше. Колаж можна скласти в розділі перегляду.");
      }).catch(function (err) { fail(err.message); });
    }
    var progress = d("[data-capviz-progress]");
    progress.value = progress.max;
    var readyIds = selection().map(function (k) { return k.id; }).filter(function (id) {
      var k = kitById(id); return k && k.status === "done";
    });
    if (!readyIds.length) {
      return load().then(renderViewer).then(function () {
        setStatus("failed", "Не вдалося створити жодного зображення" + (errors ? " (помилок: " + errors + ")" : "") +
          ". Причини – у списку нижче. Повторити можна пізніше.");
      });
    }
    var text = errors ? "Створено нових зображень: " + done + ", помилок: " + errors + ". Решту можна повторити пізніше." :
      (done ? "Нових зображень: " + done + "." : "Усі вибрані зображення вже були готові.");
    var forCollage = readyIds.slice(0, state.collage_max);
    if (readyIds.length > state.collage_max) {
      text += " Колаж вміщує до " + state.collage_max + " комплектів: інші можна позначити «У колажі» в перегляді.";
    }
    setStatus("collage", text + " Складаю колаж…");
    return makeCollage(forCollage).then(function () {
      current = 0;
      renderViewer();
      setStatus(errors ? "partial" : "done",
        text + " Колаж складено – його видно на сторінці капсули в розділі «ШІ-візуалізація».");
    }).catch(function (err) { setStatus("partial", text + " Колаж не складено: " + err.message); });
  }
  function start() {
    // Черга фіксується в момент запуску. Якщо черга порожня, колаж складається лише з наявних
    // готових вибраних зображень, без нових запитів до Gemini.
    // Після помилки комплекту наступний усе одно надсилається.
    var p = plan();
    if (!p.sel.length) return;
    step("run");
    d("[data-capviz-log]").innerHTML = "";
    var queue = p.queue, total = queue.length, done = 0, errors = 0, retry = d("[data-capviz-retry-box]").checked;
    var progress = d("[data-capviz-progress]");
    progress.max = Math.max(1, total); progress.value = 0;
    stopRequested = false;
    setRunning(true);
    setStatus("running");
    function counts() { d("[data-capviz-counts]").textContent = "Готово: " + done + " · Помилки: " + errors; }
    counts();
    function next(i) {
      if (i >= total || stopRequested) return finish(p, stopRequested && i < total, done, errors);
      var k = queue[i];
      d("[data-capviz-progress-text]").textContent = "Комплект " + (i + 1) + " з " + total + ": генерується…";
      return post(root.dataset.generateUrl, {kit: k.id, consent: "1", confirm_retry: retry ? "1" : "0"})
        .then(function (res) {
          if (res.ok) { done += 1; k.status = "done"; k.image_url = res.image_url; }
          else {
            errors += 1;
            log("Комплект " + k.kit + " образу " + k.outfit + ": " + (res.message || "не вдалося створити зображення") +
                ". Решта комплектів генерується далі.");
          }
          if (res.used != null) { state.used = res.used; state.remaining = Math.max(0, res.limit - res.used); }
        })
        .catch(function () { errors += 1; log("Комплект " + k.kit + " образу " + k.outfit + ": немає зв'язку із сервером."); })
        .then(function () { progress.value = i + 1; counts(); return next(i + 1); });
    }
    if (!total) return finish(p, false, 0, 0);
    return next(0);
  }
  d("[data-capviz-start]").addEventListener("click", start);
  d("[data-capviz-stop]").addEventListener("click", function () {
    stopRequested = true;
    d("[data-capviz-progress-text]").textContent = "Зупиняю: поточний запит завершиться, нових не буде…";
  });
  d("[data-capviz-close]").addEventListener("click", function () { dialog.close(); });
  dialog.addEventListener("close", function () {
    if (running) stopRequested = true;        // закриття вікна зупиняє чергу: нових запитів не буде
  });
  dialog.addEventListener("cancel", function () { if (running) stopRequested = true; });

  $("[data-capviz-open]").addEventListener("click", function () {
    if (running) { dialog.showModal(); return; }
    load().then(function () {
      defaultChoice();
      chooseStep();
      dialog.showModal();
    }).catch(function (err) { fail(err.message); });
  });
  d("[data-capviz-back]").addEventListener("click", function () {
    load().then(chooseStep).catch(function (err) { d("[data-capviz-progress-text]").textContent = err.message; });
  });

  load().then(renderViewer).catch(function (err) { fail(err.message); });
})();
