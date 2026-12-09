/* Форма капсули: вид і варіант, видимі початкові значення, погодні діапазони, місто прогнозу, вилучення речей.
   Усе повторно перевіряє сервер (CapsuleV3Form); скрипт лише показує потрібні поля й пропонує значення. */
(function () {
  "use strict";
  var form = document.querySelector("[data-capsule-v3-form]");
  if (!form) return;
  var q = function (s) { return form.querySelector(s); };
  var all = function (s) { return Array.prototype.slice.call(form.querySelectorAll(s)); };
  var defaults = JSON.parse(document.getElementById("capsule-v3-defaults").textContent);
  var checked = function (name) { return (q('input[name="' + name + '"]:checked') || {}).value; };
  var outfits = q('[name="outfits"]'), dressy = q('[name="dressy"]');
  var dressyEvent = q('[name="dressy_event"]'), dressyOutfits = q('[name="dressy_outfits"]');
  // Поля, які користувач змінив сам: типові значення варіанта їх більше не перезаписують.
  var touched = {};
  var defaultFields = [["outfits", outfits], ["dressy", dressy], ["dressy_event", dressyEvent],
                       ["dressy_outfits", dressyOutfits]];
  function valueOf(el) { return el.type === "checkbox" ? el.checked : String(el.value); }

  function variant() { return checked("kind") === "seasonal" ? checked("character") : checked("travel_variant"); }

  // Показує поля, що стосуються вибраного виду, варіанта, особливих подій і погодного режиму
  // (ті самі групи, що й CapsuleV3Form.inactive_fields), і попередження «образів більше, ніж днів».
  function sync() {
    var kind = checked("kind"), v = variant(), mode = checked("weather_mode");
    // Для сезонної капсули прогнозу немає: якщо він був вибраний, перемикаємо на режим за сезоном.
    if (kind === "seasonal" && mode === "forecast") {
      var season = q('input[name="weather_mode"][value="season"]');
      if (season) { season.checked = true; mode = "season"; }
    }
    all("[data-show-kind]").forEach(function (el) { el.hidden = el.dataset.showKind !== kind; });
    all("[data-variant-hint]").forEach(function (el) { el.hidden = el.dataset.variantHint !== v; });
    var work = v === "business" || (kind === "seasonal" && (v === "work" || v === "mixed"));
    all("[data-show-work]").forEach(function (el) { el.hidden = !work; });
    all("[data-show-work-event]").forEach(function (el) { el.hidden = kind !== "seasonal"; });
    all("[data-show-dressy]").forEach(function (el) { el.hidden = !dressy.checked; });
    // Ділова поїздка - лише робочі образи: блок особливих подій ховається (сервер їх для неї теж не враховує),
    // а вибір користувача зберігається для інших варіантів.
    var business = kind === "travel" && v === "business";
    all("[data-hide-business]").forEach(function (el) { el.hidden = business; });
    all("[data-show-business]").forEach(function (el) { el.hidden = !business; });
    all("[data-dresscode-for]").forEach(function (el) {
      el.hidden = (el.dataset.dresscodeFor === "business") !== business;
    });
    all("[data-show-weather]").forEach(function (el) { el.hidden = el.dataset.showWeather.split(" ").indexOf(mode) < 0; });
    dressyOutfits.max = outfits.value || 20;
    var warn = q("[data-n-days-warning]"), days = Number(q('[name="days"]').value), n = Number(outfits.value);
    if (warn) {
      warn.hidden = !(mode === "forecast" && days && n > days);
      warn.textContent = warn.hidden ? "" : "Ви вибрали більше образів, ніж днів. За потреби зменште кількість образів.";
    }
  }

  // Типові значення вибраного варіанта підставляються лише в поля, яких користувач ще не змінював.
  // Кількість днів прогнозу на кількість образів не впливає.
  function applyDefaults() {
    var d = defaults[variant()];
    if (!d) return;
    defaultFields.forEach(function (pair) {
      var name = pair[0], el = pair[1];
      if (touched[name]) return;
      if (el.type === "checkbox") el.checked = !!d[name]; else el.value = d[name];
    });
  }
  // Після повернення форми з сервера значення, що відрізняються від типових, - це вибір користувача.
  (function markTouchedFromValues() {
    var d = defaults[variant()];
    if (!d) return;
    defaultFields.forEach(function (pair) {
      var el = pair[1], def = d[pair[0]];
      if (valueOf(el) !== (el.type === "checkbox" ? !!def : String(def))) touched[pair[0]] = true;
    });
  })();

  // Ручні погодні діапазони: кожен рядок - окрема умова; значення зберігаються JSON у прихованому полі
  // manual_conditions. Не більше 6 рядків (MAX_MANUAL_CONDITIONS форми).
  var manualInput = q('[name="manual_conditions"]'), manualBody = q("[data-manual-rows]");
  var manual = [];
  try { manual = JSON.parse(manualInput.value || "[]"); } catch (e) { manual = []; }
  if (!Array.isArray(manual) || !manual.length) manual = [{t_min: "", t_max: ""}];

  function saveManual() { manualInput.value = JSON.stringify(manual); }
  function renderManual() {
    manualBody.innerHTML = "";
    manual.forEach(function (c, i) {
      var tr = document.createElement("tr");
      ["t_min", "t_max"].forEach(function (key) {
        var td = document.createElement("td"), input = document.createElement("input");
        input.type = "number"; input.step = "1"; input.min = "-60"; input.max = "60";
        input.className = "form-control form-control-sm"; input.value = c[key];
        input.dataset.index = i; input.dataset.key = key;
        input.setAttribute("aria-label", (key === "t_min" ? "Мінімальна" : "Максимальна") + " температура, діапазон " + (i + 1));
        td.appendChild(input); tr.appendChild(td);
      });
      var td = document.createElement("td");
      if (manual.length > 1) {
        var b = document.createElement("button");
        b.type = "button"; b.className = "btn btn-sm btn-link"; b.textContent = "Прибрати"; b.dataset.remove = i;
        td.appendChild(b);
      }
      tr.appendChild(td); manualBody.appendChild(tr);
    });
    q("[data-add-manual]").hidden = manual.length >= 6;
    saveManual();
  }
  manualBody.addEventListener("input", function (e) {
    var t = e.target;
    if (t.dataset.key) { manual[Number(t.dataset.index)][t.dataset.key] = t.value === "" ? "" : Number(t.value); saveManual(); }
  });
  manualBody.addEventListener("click", function (e) {
    var b = e.target.closest("[data-remove]");
    if (b) { manual.splice(Number(b.dataset.remove), 1); renderManual(); }
  });
  q("[data-add-manual]").addEventListener("click", function () {
    if (manual.length < 6) { manual.push({t_min: "", t_max: ""}); renderManual(); }
  });

  all('input[name="kind"], input[name="travel_variant"], input[name="character"]').forEach(function (el) {
    el.addEventListener("change", function () { sync(); applyDefaults(); sync(); });
  });
  all('input[name="weather_mode"]').forEach(function (el) { el.addEventListener("change", sync); });
  defaultFields.forEach(function (pair) {
    ["input", "change"].forEach(function (type) {
      pair[1].addEventListener(type, function (e) { if (e.isTrusted) touched[pair[0]] = true; sync(); });
    });
  });
  q('[name="days"]').addEventListener("change", sync);

  // Місто прогнозу: вибір із підказок заповнює приховані назву й координати, очищення поля їх скидає.
  var city = q("#capsule-city"), label = q('[name="city_label"]'), lat = q('[name="city_lat"]'), lon = q('[name="city_lon"]');
  if (city && window.ShafoladCityAutocomplete) {
    var ac = window.ShafoladCityAutocomplete(city, {
      url: form.dataset.geocodeUrl,
      onSelect: function (p) { label.value = p.label; lat.value = p.lat; lon.value = p.lon; },
      onClear: function () { label.value = ""; lat.value = ""; lon.value = ""; }
    });
    if (lat.value && lon.value) ac.preset({label: label.value || city.value});
  }

  // Вилучення речей: кнопки лише позначають речі, новий підбір - однією дією з панелі внизу.
  var pending = [];
  var bar = document.querySelector("[data-exclude-bar]");
  // Стан «Формуємо капсулу знову…» вмикається лише після справжнього надсилання форми (подія submit, яку ніхто
  // не скасував) і знімається, якщо сторінку повернуто кнопкою «Назад» (bfcache).
  var BUSY = "[data-exclude], [data-exclude-apply], [data-exclude-cancel], [data-clear-excluded], [data-capsule-submit]";
  var sending = false;
  var repeating = false;      // повторне формування (вилучення речей або «Повернути всі»), а не перше
  function setBusy(on) {
    sending = on;
    var note = document.querySelector("[data-capsule-busy]");
    // «Формуємо капсулу знову…» - лише під час повторного формування; під час першого у формі видно
    // «Триває підбір образів…».
    if (note) note.hidden = !(on && repeating);
    document.querySelectorAll(BUSY).forEach(function (b) { b.disabled = on; });
    q("[data-capsule-wait]").hidden = !on;
    if (bar) renderPending();
  }
  // Повторне формування з поточними вилученими речами. Якщо надсилання не відбулося, поле вилучених речей
  // повертається до попереднього значення, а кнопки лишаються активними.
  function rerun(field, previous) {
    repeating = true;
    if (form.requestSubmit) form.requestSubmit();
    else { setBusy(true); form.submit(); }
    window.setTimeout(function () {
      if (!sending) {
        repeating = false;
        if (field) field.value = previous;
      }
    }, 0);
  }
  function renderPending() {
    document.querySelectorAll("[data-exclude]").forEach(function (b) {
      var on = pending.indexOf(b.dataset.exclude) >= 0;
      b.textContent = on ? "Повернути" : "Вилучити";
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
    document.querySelectorAll("[data-exclude-item]").forEach(function (li) {
      li.classList.toggle("is-excluded", pending.indexOf(li.dataset.excludeItem) >= 0);
    });
    if (bar) {
      bar.hidden = !pending.length;
      bar.querySelector("[data-exclude-count]").textContent =
        sending ? "Формуємо капсулу знову…" : "Вилучено речей: " + pending.length;
    }
  }
  document.addEventListener("click", function (e) {
    var c = e.target.closest("[data-confirm]");
    if (c && !window.confirm(c.dataset.confirm)) { e.preventDefault(); return; }
    var ex = e.target.closest("[data-exclude]");
    if (ex) {
      var i = pending.indexOf(ex.dataset.exclude);
      if (i < 0) pending.push(ex.dataset.exclude); else pending.splice(i, 1);
      renderPending(); return;
    }
    if (e.target.closest("[data-exclude-cancel]")) { pending = []; renderPending(); return; }
    if (e.target.closest("[data-exclude-apply]") && pending.length) {
      var field = q('[name="excluded"]'), before = field.value, ids = before ? before.split(",") : [];
      pending.forEach(function (id) { if (ids.indexOf(id) < 0) ids.push(id); });
      field.value = ids.join(","); rerun(field, before); return;
    }
    if (e.target.closest("[data-clear-excluded]")) {
      var excluded = q('[name="excluded"]'), was = excluded.value;
      excluded.value = ""; rerun(excluded, was);
    }
  });
  form.addEventListener("submit", function (e) {
    if (sending) { e.preventDefault(); return; }       // повторне надсилання (наприклад, Enter) не потрібне
    // інші обробники можуть скасувати надсилання: перевірка - після них, у тому самому циклі подій
    window.setTimeout(function () { if (!e.defaultPrevented) setBusy(true); }, 0);
  });
  window.addEventListener("pageshow", function (e) {
    if (e.persisted || sending) { repeating = false; setBusy(false); }
  });
  renderManual(); sync();
})();
