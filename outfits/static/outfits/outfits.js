/* ШафоЛад: сторінка підбору образів. Без скрипту форма працює так само.
   Перший блок показує типові формальність і місце вибраної події й вимикає недопустимі рівні формальності
   (дані беруться з data-атрибутів плиток подій); остаточна перевірка - на сервері. */
(function () {
  "use strict";
  var params = document.getElementById("params");
  document.querySelectorAll("[data-open-params]").forEach(function (b) {
    b.addEventListener("click", function () {
      if (!params) return;
      params.open = true;
      params.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });

  var formality = document.getElementById("id_formality");
  var defFormality = document.querySelector("[data-default-formality]");
  var defVenue = document.querySelector("[data-default-venue]");
  function sync() {
    var checked = document.querySelector('input[name="event"]:checked');
    if (!checked) return;
    var tile = checked.closest(".sl-event-tile");
    if (defFormality) defFormality.textContent = "За замовчуванням для події: " + tile.dataset.formality + ".";
    var noVenue = tile.dataset.venueCode === "unknown";
    if (defVenue) defVenue.textContent = noVenue
      ? "Для цієї події типового місця немає: оберіть місце (обов'язково)."
      : "За замовчуванням для події: " + tile.dataset.venue + ".";
    if (noVenue && defVenue) {                       // поле місця - у «Додаткових параметрах»: відкриваємо їх
      var more = defVenue.closest("details");
      if (more) more.open = true;
    }
    if (formality) {
      var allowed = (tile.dataset.formalityOptions || "").split(",");
      Array.prototype.forEach.call(formality.options, function (o) {
        o.disabled = o.value !== "" && allowed.indexOf(o.value) === -1;
        if (o.disabled && o.selected) formality.value = "";
      });
    }
  }
  document.querySelectorAll('input[name="event"]').forEach(function (r) { r.addEventListener("change", sync); });
  sync();
})();

/* Погода за містом (Open-Meteo). Лише заповнює наявні поля температури; їх можна змінити вручну.
   Місто вибирається зі списку автодоповнення (спільний компонент ShafoladCityAutocomplete).
   Автоматичні значення, що стали застарілими (змінено дату, місто чи час), очищаються з повідомленням;
   значення, змінені вручну, вважаються ручними й не очищаються.
   Ключ прогнозу (дата|координати|початок|кінець) зберігається в прихованому полі w_auto. Непорожнє w_auto
   означає, що температури взято з прогнозу: тоді сервер сам повторно запитує прогноз, звіряє температури
   й лише після цього враховує опади. */
(function () {
  "use strict";
  var box = document.querySelector("[data-weather]");
  if (!box || !window.fetch || !window.ShafoladCityAutocomplete) return;
  var city = document.getElementById("weather-city");
  var start = document.getElementById("weather-start");
  var end = document.getElementById("weather-end");
  var day = document.getElementById("id_day");
  var tMin = document.getElementById("id_t_min");
  var tMax = document.getElementById("id_t_max");
  var status = box.querySelector("[data-weather-status]");
  var button = box.querySelector("[data-weather-fetch]");
  var place = null;
  var fetched = null;
  var wLabel = document.getElementById("weather-w-label");
  var wLat = document.getElementById("weather-w-lat");
  var wLon = document.getElementById("weather-w-lon");
  var wAuto = document.getElementById("weather-w-auto");
  function remember() {           // місто й стан прогнозу переживають перезавантаження після «Підібрати образи»
    wLabel.value = place ? place.label : ""; wLat.value = place ? place.lat : ""; wLon.value = place ? place.lon : "";
    wAuto.value = fetched || "";
  }

  function say(text, kind, html) {
    status.className = "sl-analyze-status" + (kind ? " is-" + kind : "");
    if (html) { status.innerHTML = html; } else { status.textContent = text || ""; }
  }
  function isAuto(el) { return el.dataset.weatherAuto === "1"; }
  function setAuto(el, value) { el.value = value; el.dataset.weatherAuto = "1"; }
  function num(v) { return Number(String(v).replace(",", ".")); }   // захист від десяткової коми локалізації
  function key() {   // координати як числа: «49.4400» з сервера й 49.44 з пошуку дають той самий ключ
    return [day.value, place ? num(place.lat) + "," + num(place.lon) : "", start.value, end.value].join("|");
  }
  function invalidate() {
    if (!fetched || fetched === key()) return;
    var cleared = false;
    [tMin, tMax].forEach(function (el) { if (isAuto(el)) { el.value = ""; delete el.dataset.weatherAuto; cleared = true; } });
    fetched = null;
    remember();
    if (!cleared) return;
    // Якщо місто вибрано, а час заповнено коректно, одразу запитуємо новий прогноз для нових параметрів.
    if (place && day.value && !!start.value === !!end.value) { getForecast("Параметри змінено: отримуємо новий прогноз…"); }
    else { say("Прогноз скинуто: змінено дату, місто або час. Отримайте прогноз знову або введіть температуру вручну.", "error"); }
  }
  var ac = window.ShafoladCityAutocomplete(city, {
    url: box.dataset.geocodeUrl,
    onSelect: function (p) { place = p; invalidate(); remember(); },
    onClear: function () { place = null; invalidate(); remember(); },
  });
  if (wLat.value && wLon.value && wLabel.value) {                 // місто з попереднього підбору
    place = {label: wLabel.value, lat: wLat.value, lon: wLon.value};
    ac.preset(place);
  } else if (box.dataset.homeLat && box.dataset.homeLon && box.dataset.homeName) {
    place = {label: box.dataset.homeName, lat: box.dataset.homeLat, lon: box.dataset.homeLon};
    ac.preset(place);
  }
  if (place && wAuto.value && wAuto.value === key() && tMin.value !== "") {   // температури з того самого прогнозу
    fetched = wAuto.value;
    [tMin, tMax].forEach(function (el) { if (el.value !== "") el.dataset.weatherAuto = "1"; });
  }
  remember();
  [tMin, tMax].forEach(function (el) { el.addEventListener("input", function () { delete el.dataset.weatherAuto; }); });
  [day, start, end].forEach(function (el) { el.addEventListener("change", invalidate); });

  function getForecast(busyText) {
    if (!place) { say(city.value.trim() ? "Оберіть населений пункт зі списку під полем міста." : "Вкажіть місто.", "error"); return; }
    if (!day.value) { say("Спершу вкажіть дату.", "error"); return; }
    if (!!start.value !== !!end.value) {
      say("Вкажіть і час початку, і час завершення або залиште обидва поля порожніми (тоді діє 08:00–20:00).", "error");
      return;
    }
    say(busyText || "Отримуємо прогноз…", "busy");
    var requestedKey = key();
    var q = ["lat=" + num(place.lat), "lon=" + num(place.lon), "day=" + day.value, "start=" + start.value, "end=" + end.value].join("&");
    fetch(box.dataset.forecastUrl + "?" + q, {credentials: "same-origin"}).then(function (r) { return r.json(); }).then(function (res) {
      if (!res.ok) { say(res.message, "error"); return; }
      if (requestedKey !== key()) { say("Параметри змінилися під час запиту. Отримайте прогноз ще раз.", "error"); return; }
      setAuto(tMin, res.t_min);
      setAuto(tMax, res.t_max);
      fetched = requestedKey;
      remember();
      var rain = res.precipitation_probability_max == null ? "" :
        " Імовірність опадів (максимальна за інтервал): " + res.precipitation_probability_max + " %.";
      var fmt = function (v) { return String(v).replace(".", ","); };
      if (res.rain_mm != null) rain += " Дощ: " + fmt(res.rain_mm) + " мм.";
      if (res.snowfall_cm != null) rain += " Сніг: " + fmt(res.snowfall_cm) + " см.";
      var esc = function (t) { var d = document.createElement("div"); d.textContent = t; return d.innerHTML; };
      say("", "ok", esc("Прогноз для «" + place.label + "», " + day.value.split("-").reverse().join(".") +
          ", інтервал " + res.interval + (res.with_margin ? " (з запасом 1 год)" : "") + ": " +
          res.t_min + "…" + res.t_max + " °C." + rain) +
          ' <a href="' + res.attribution_url + '" target="_blank" rel="noopener">' + esc(res.attribution) + "</a>");
    }).catch(function () { say("Сервіс погоди не відповідає. Введіть температуру вручну.", "error"); });
  }
  button.addEventListener("click", function () { getForecast(); });
})();
