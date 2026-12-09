/* ШафоЛад: мінімальні покращення інтерфейсу. Без цього файлу всі форми
   працюють так само, сервер виконує ту саму перевірку. */
(function () {
  "use strict";

  // Попередній перегляд вибраної фотографії (лише в браузері, нічого не надсилає).
  document.querySelectorAll("[data-upload]").forEach(function (zone) {
    var input = zone.querySelector('input[type="file"]');
    var preview = zone.querySelector(".sl-upload-preview");
    var name = zone.querySelector("[data-upload-name]");
    if (!input || !preview) return;
    input.addEventListener("change", function () {
      var file = input.files && input.files[0];
      if (!file) { zone.classList.remove("has-preview"); return; }
      if (preview.dataset.url) URL.revokeObjectURL(preview.dataset.url);
      var url = URL.createObjectURL(file);
      preview.dataset.url = url;
      preview.onerror = function () {
        // Браузер не показує HEIC: файл усе одно буде прийнято й конвертовано на сервері.
        zone.classList.remove("has-preview");
        if (name) name.textContent = file.name + " (попередній перегляд недоступний, фото буде конвертовано)";
      };
      preview.src = url;
      zone.classList.add("has-preview");
      if (name) name.textContent = file.name;
    });
  });

  // На широкому екрані блок фільтрів відкритий одразу.
  var filters = document.querySelector(".sl-filters");
  if (filters && window.matchMedia("(min-width: 768px)").matches) filters.open = true;

  // Колір або підкатегорію не можна вибрати в обох групах одночасно.
  // Сервер перевіряє те саме; тут лише зручність.
  document.querySelectorAll("[data-exclusive-pair]").forEach(function (group) {
    var otherName = group.getAttribute("data-exclusive-pair");
    group.addEventListener("change", function (event) {
      var input = event.target;
      if (input.type !== "checkbox" || !input.checked) return;
      var twin = document.querySelector('input[name="' + otherName + '"][value="' + input.value + '"]');
      if (twin && twin.checked) twin.checked = false;
    });
  });
})();

/* Фільтри гардероба: випадні списки з галочками; застосовуються кнопкою «Застосувати».
   Сортування застосовується одразу після вибору. */
(function () {
  "use strict";
  var form = document.getElementById("wardrobe-filters");
  if (!form) return;
  var sort = form.querySelector('select[name="sort"]');
  if (sort) sort.addEventListener("change", function () { form.submit(); });
  var drops = form.querySelectorAll("details.sl-dropdown");
  drops.forEach(function (d) {
    var summary = d.querySelector("summary");
    d.addEventListener("toggle", function () {
      if (d.open) drops.forEach(function (o) { if (o !== d) o.open = false; });
    });
    d.addEventListener("change", function () {
      var n = d.querySelectorAll("input:checked").length;
      summary.textContent = n ? "вибрано: " + n : summary.getAttribute("data-empty");
    });
  });
  document.addEventListener("click", function (e) {
    drops.forEach(function (d) { if (d.open && !d.contains(e.target)) d.open = false; });
  });
})();

/* Після успішного збереження форми кнопка «Назад» (у браузері чи на мишці) не повертає на цю форму,
   а одразу веде до гардероба на те саме місце. Якщо збереження не вдалося, форма відкривається як звичайно. */
(function () {
  "use strict";
  var KEY = "sl-done:" + location.pathname;
  var form = document.querySelector("form[data-done-redirect]");
  var nav = (performance.getEntriesByType && performance.getEntriesByType("navigation")[0]) || {};
  window.addEventListener("pageshow", function (e) {
    var target = sessionStorage.getItem(KEY);
    if (target && (e.persisted || nav.type === "back_forward")) {
      sessionStorage.removeItem(KEY);
      location.replace(target);
    } else if (!e.persisted && nav.type !== "back_forward") {
      sessionStorage.removeItem(KEY);
    }
  });
  if (form) {
    form.addEventListener("submit", function () { sessionStorage.setItem(KEY, form.getAttribute("data-done-redirect")); });
  }
})();

/* Автодоповнення міста (спільне для «Параметрів» і «Образів»).
   Пошук через сервер (Open-Meteo Geocoding, з фільтром країн) із затримкою після введення; застарілі відповіді
   ігноруються; вибір мишею або клавіатурою (стрілки, Enter, Escape). Після зміни тексту вибір скидається. */
window.ShafoladCityAutocomplete = function (input, options) {
  "use strict";
  var MIN_CHARS = 2, DELAY = 350;
  var seq = 0, timer = null, items = [], active = -1, picked = null;
  var wrap = document.createElement("div");
  wrap.className = "sl-ac";
  input.parentNode.insertBefore(wrap, input);
  wrap.appendChild(input);
  var list = document.createElement("ul");
  var listId = (input.id || "city") + "-ac-list";
  list.id = listId; list.className = "sl-ac-list"; list.setAttribute("role", "listbox"); list.hidden = true;
  wrap.appendChild(list);
  var hint = document.createElement("div");
  hint.className = "sl-ac-hint"; hint.setAttribute("aria-live", "polite");
  wrap.appendChild(hint);
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-controls", listId);
  input.setAttribute("aria-expanded", "false");
  input.setAttribute("autocomplete", "off");

  function close() { list.hidden = true; input.setAttribute("aria-expanded", "false"); active = -1; input.removeAttribute("aria-activedescendant"); }
  function mark(place) {
    picked = place;
    input.classList.toggle("is-picked", !!place);
    hint.textContent = place ? "✓ Вибрано: " + place.label : "";
  }
  function render() {
    list.innerHTML = "";
    items.forEach(function (it, k) {
      var li = document.createElement("li");
      li.id = listId + "-" + k; li.setAttribute("role", "option"); li.className = "sl-ac-option";
      li.textContent = it.label;
      li.addEventListener("mousedown", function (e) { e.preventDefault(); choose(k); });
      list.appendChild(li);
    });
    list.hidden = !items.length;
    input.setAttribute("aria-expanded", items.length ? "true" : "false");
  }
  function highlight(k) {
    active = k;
    Array.prototype.forEach.call(list.children, function (li, n) { li.classList.toggle("is-active", n === k); li.setAttribute("aria-selected", n === k ? "true" : "false"); });
    if (k >= 0) input.setAttribute("aria-activedescendant", listId + "-" + k);
  }
  function choose(k) {
    var place = items[k];
    if (!place) return;
    input.value = place.label;
    close(); mark(place);
    if (options.onSelect) options.onSelect(place);
  }
  function search() {
    var q = input.value.trim();
    var my = ++seq;
    if (q.length < MIN_CHARS) { items = []; render(); hint.textContent = q ? "Введіть щонайменше " + MIN_CHARS + " символи." : ""; return; }
    hint.textContent = "Шукаємо…";
    fetch(options.url + "?q=" + encodeURIComponent(q), {credentials: "same-origin"})
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (my !== seq) return;                     // відповідь на старіший запит
        if (!res.ok) { items = []; render(); hint.textContent = res.message; return; }
        items = res.results; render(); highlight(-1);
        hint.textContent = "Оберіть населений пункт зі списку.";
      })
      .catch(function () { if (my === seq) { items = []; render(); hint.textContent = "Пошук міста зараз недоступний."; } });
  }
  input.addEventListener("input", function () {
    if (picked) { mark(null); if (options.onClear) options.onClear(); }
    clearTimeout(timer);
    timer = setTimeout(search, DELAY);
  });
  input.addEventListener("keydown", function (e) {
    // Enter у полі міста ніколи не відправляє всю форму (підбір образів чи збереження профілю).
    if (e.key === "Enter") {
      e.preventDefault();
      if (!list.hidden && active >= 0) { choose(active); return; }
      if (!picked) { if (items.length) { render(); } else { clearTimeout(timer); search(); } }
      return;
    }
    if (list.hidden) {
      if (e.key === "ArrowDown" && items.length && !picked) { e.preventDefault(); render(); highlight(0); }
      return;
    }
    if (e.key === "ArrowDown") { e.preventDefault(); highlight(Math.min(active + 1, items.length - 1)); }
    else if (e.key === "ArrowUp") { e.preventDefault(); highlight(Math.max(active - 1, 0)); }
    else if (e.key === "Escape") { close(); }
  });
  input.addEventListener("blur", function () { setTimeout(close, 150); });
  return {
    selected: function () { return picked; },
    preset: function (place) { mark(place); },
  };
};

/* «Параметри»: місто профілю з автодоповненням. Координати потрапляють у приховані поля лише після вибору зі
   списку; зміна тексту їх очищає. */
(function () {
  "use strict";
  var box = document.querySelector("[data-city-picker]");
  if (!box || !window.fetch) return;
  var form = box.closest("form");
  var name = form.querySelector('input[name="base_location_name"]');
  var label = form.querySelector('input[name="geo_label"]');
  var lat = form.querySelector('input[name="geo_lat"]');
  var lon = form.querySelector('input[name="geo_lon"]');
  var ac = window.ShafoladCityAutocomplete(name, {
    url: box.dataset.geocodeUrl,
    onSelect: function (p) { label.value = p.label; lat.value = p.lat; lon.value = p.lon; },
    onClear: function () { label.value = ""; lat.value = ""; lon.value = ""; },
  });
  if (box.dataset.saved) ac.preset({label: name.value});
})();

/* «Параметри»: погодні налаштування. «Повернути» лише підставляє запропоноване значення в поле (зберігає
   кнопка «Зберегти погодні налаштування»); рядок «Запропоновано» видно, доки значення відрізняється.
   Сервер перевіряє все самостійно; тут лише зручність. */
(function () {
  "use strict";
  var block = document.querySelector("[data-weather-settings]");
  if (!block) return;
  function num(text) {
    var t = String(text || "").trim().replace(",", ".").replace("\u2212", "-");
    return /^[+-]?\d+(\.\d+)?$/.test(t) ? parseFloat(t) : null;
  }
  block.querySelectorAll("[data-weather-row]").forEach(function (row) {
    var input = row.querySelector("input");
    var line = row.querySelector("[data-weather-suggested]");
    var reset = row.querySelector("[data-weather-reset]");
    if (!input || !line) return;
    function sync() {
      var v = input.value.trim(), s = num(input.dataset.suggested);
      line.hidden = v === "" || (num(v) !== null && Math.abs(num(v) - s) < 1e-9);
    }
    input.addEventListener("input", sync);
    if (reset) reset.addEventListener("click", function () {
      input.value = input.dataset.suggested;
      sync();
      input.focus();
    });
  });

  /* Стан сторінки після збереження, відновлення чи помилки: сервер обробляє форму звичайним способом (POST, потім перенаправлення
     або сторінка з помилками), а тут перед надсиланням запам'ятовуються позиція прокручування і розгорнуті блоки
     (sessionStorage цієї вкладки) і після завантаження відновлюються. Групи з помилками сервер відкриває сам. */
  var KEY = "sl-weather-state";
  var form = document.getElementById("sl-weather-form");
  var outer = block.querySelector("details.sl-weather-block");
  function panels() { return Array.prototype.slice.call(block.querySelectorAll("details")); }
  if (form) form.addEventListener("submit", function () {
    try {
      sessionStorage.setItem(KEY, JSON.stringify({path: location.pathname, at: Date.now(), y: window.scrollY,
        open: panels().map(function (d) { return d.open; })}));
    } catch (e) { /* сховище недоступне - сторінка працює без відновлення стану */ }
  });
  var state = null;
  try {
    state = JSON.parse(sessionStorage.getItem(KEY) || "null");
    sessionStorage.removeItem(KEY);
  } catch (e) { state = null; }
  var fresh = state && state.path === location.pathname && Date.now() - state.at < 10 * 60 * 1000;
  var params = new URLSearchParams(location.search);
  var error = block.querySelector(".has-error input");
  if (fresh) {
    var list = panels();
    (state.open || []).forEach(function (open, i) {
      if (list[i] && open) list[i].open = true;     // лише відкриваємо: групи з помилками лишаються відкритими
    });
    if (outer && (params.has("weather") || error)) outer.open = true;
    window.scrollTo(0, state.y || 0);
  } else if (params.has("weather") || error) {
    block.scrollIntoView({block: "start"});          // без збереженого стану: до блоку налаштувань
  }
  if (error) {
    var r = error.getBoundingClientRect();
    if (r.top < 0 || r.bottom > window.innerHeight) error.scrollIntoView({block: "center"});
    error.focus({preventScroll: true});
  }
  if (params.has("weather") && window.history && history.replaceState) {
    params.delete("weather");                         // повторне оновлення сторінки не показує повідомлення знову
    history.replaceState(null, "", location.pathname + (params.toString() ? "?" + params : "") + location.hash);
  }
})();