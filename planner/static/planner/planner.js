/* Календар: керування формою події, послідовний підбір образів для кількох днів із можливістю зупинки,
   групове збереження без зміни позиції прокрутки та оновлення стану після повернення «Назад».
   Перевірка даних виконується на сервері. */
(function () {
  "use strict";

  // ---------------------------------------------------------------- форма події
  var form = document.querySelector("[data-planner-event-form]");
  if (form) {
    var events = [];
    try { events = JSON.parse(document.getElementById("planner-events").textContent); } catch (e) { events = []; }
    var type = form.querySelector('[name="event_type"]');
    var formality = form.querySelector('[name="formality"]');
    var note = form.querySelector("[data-planner-formality-note]");
    var labels = {1: "повсякденний", 2: "напівформальний", 3: "формальний"};
    function syncFormality() {
      var ev = events.filter(function (x) { return x.code === type.value; })[0];
      if (!ev) return;
      Array.prototype.forEach.call(formality.options, function (opt) {
        if (!opt.value) return;
        var ok = ev.formality_options.indexOf(Number(opt.value)) !== -1;
        opt.disabled = !ok;
        if (!ok && opt.selected) formality.value = "";
      });
      note.textContent = "Типова для ситуації: " + (labels[ev.formality] || ev.formality) + ".";
      var venueNote = form.querySelector("[data-planner-venue-note]");
      if (venueNote) venueNote.textContent = ev.venue === "unknown" ?
        "Для цієї ситуації типового місця немає: оберіть місце (обов'язково)." : "";
    }
    type.addEventListener("change", syncFormality);
    syncFormality();

    var allDay = form.querySelector('[name="all_day"]');
    function syncTime() {
      form.querySelectorAll("[data-planner-time]").forEach(function (el) { el.hidden = allDay.checked; });
    }
    allDay.addEventListener("change", syncTime);
    syncTime();

    // Місто: координати записуються лише після вибору з підказок; зміна тексту скидає вибір.
    var place = form.querySelector('[name="place_name"]');
    var lat = form.querySelector('[name="place_lat"]'), lon = form.querySelector('[name="place_lon"]');
    var list = form.querySelector("[data-planner-suggest]");
    var status = form.querySelector("[data-planner-place-status]");
    var timer = null, chosen = place.value;
    function clearList() { list.innerHTML = ""; list.hidden = true; }
    function choose(p) {
      place.value = p.label; lat.value = p.lat; lon.value = p.lon; chosen = p.label;
      status.textContent = "✓ Вибрано: " + p.label;
      clearList();
    }
    place.addEventListener("input", function () {
      if (place.value !== chosen) { lat.value = ""; lon.value = ""; status.textContent = ""; }
      clearTimeout(timer);
      var q = place.value.trim();
      if (q.length < 2) { clearList(); return; }
      timer = setTimeout(function () {
        fetch(form.dataset.geocodeUrl + "?q=" + encodeURIComponent(q), {credentials: "same-origin"})
          .then(function (r) { return r.json(); })
          .then(function (res) {
            clearList();
            if (!res.ok) { status.textContent = res.message || "Не вдалося знайти місто."; return; }
            if (!res.results.length) { status.textContent = "Нічого не знайдено."; return; }
            res.results.forEach(function (p) {
              var li = document.createElement("li");
              var b = document.createElement("button");
              b.type = "button"; b.className = "btn btn-sm btn-link text-start"; b.textContent = p.label;
              b.addEventListener("click", function () { choose(p); });
              li.appendChild(b); list.appendChild(li);
            });
            list.hidden = false;
          })
          .catch(function () { status.textContent = "Немає зв'язку із сервером."; });
      }, 350);
    });
  }

  // ---------------------------------------------------------------- спільне
  function csrf(formEl) {
    var el = formEl.querySelector('[name="csrfmiddlewaretoken"]') || document.querySelector('[name="csrfmiddlewaretoken"]');
    return el ? el.value : "";
  }
  function post(url, data, formEl) {
    return fetch(url, {method: "POST", credentials: "same-origin", body: data,
                       headers: {"X-Requested-With": "fetch", "X-CSRFToken": csrf(formEl)}})
      .then(function (r) { if (!r.ok) throw new Error(String(r.status)); return r.json(); });
  }
  // Підбір лише явно: run=1 прибирається з адреси, тож «Назад» і оновлення сторінки не запускають модель C.
  function dropRunParam() {
    if (!window.history || !history.replaceState) return;
    var url = new URL(window.location.href);
    if (url.searchParams.get("run") !== "1") return;
    url.searchParams.delete("run");
    history.replaceState(history.state, "", url.pathname + (url.search ? url.search : "") + url.hash);
  }

  // ---------------------------------------------------------------- черга днів і групове збереження
  var queue = document.querySelector("[data-planner-queue]");
  var batch = document.querySelector("[data-planner-batch]");
  if (queue) {
    var days = Array.prototype.slice.call(queue.querySelectorAll("[data-planner-queue-day]"));
    var stop = document.querySelector("[data-planner-queue-stop]");
    var qstatus = document.querySelector("[data-planner-queue-status]");
    var running = queue.dataset.run === "1";
    var stopped = false, k = 0;
    dropRunParam();
    if (running) {
      stop.hidden = false;
      stop.addEventListener("click", function () { stopped = true; stop.disabled = true; qstatus.textContent = "Зупиняю після поточного дня…"; });
    }
    function next() {
      while (k < days.length && !days[k].querySelector("[data-planner-queue-wait]").textContent.match(/Очікує/)) k++;
      if (k >= days.length || stopped) {
        stop.hidden = true;
        if (running) qstatus.textContent = stopped ? "Зупинено. Решту днів можна підібрати кнопкою вгорі." : "Підбір завершено.";
        updateCount();
        return;
      }
      var box = days[k], wait = box.querySelector("[data-planner-queue-wait]");
      wait.textContent = running ? "Підбираю образи…" : "Завантажую…";
      if (running) qstatus.textContent = "Підбір: день " + (k + 1) + " з " + days.length + ". Уже показані образи можна вибирати й зберігати.";
      fetch(box.dataset.url, {credentials: "same-origin", cache: "no-store", headers: {"X-Requested-With": "fetch"}})
        .then(function (r) { if (!r.ok) throw new Error(); return r.text(); })
        .then(function (html) {
          var holder = document.createElement("div");
          holder.innerHTML = html;            // фрагмент сервера: шаблон Django з автоекрануванням
          wait.replaceWith(holder);           // день додається цілком - неповних карток у формі немає
          fillPrefSelects(holder);
          updateCount();
        })
        .catch(function () { wait.textContent = "Не вдалося завантажити цей день. Відкрийте його за посиланням «Переглянути день»."; })
        .then(function () { k++; next(); });
    }
    next();
  }

  var submitBtn = batch ? batch.querySelector("[data-batch-submit]") : null;
  var countEl = batch ? batch.querySelector("[data-batch-count]") : null;
  var linksEl = batch ? batch.querySelector("[data-batch-links]") : null;
  var saving = false;
  var lastSummary = "";            // підсумок останнього збереження - лишається в панелі, доки є що показати
  function picked() {
    return batch ? Array.prototype.slice.call(batch.querySelectorAll("[data-pick]:checked")) : [];
  }
  function updateCount() {
    if (!batch) return;
    var n = picked().length;
    submitBtn.disabled = saving || n === 0;
    if (saving) { countEl.textContent = "Зберігаю…"; return; }
    var pending = n ? "Вибрано: " + n + ". Ще не збережено - натисніть «Зберегти вибрані образи»." : "";
    if (lastSummary) countEl.textContent = lastSummary + (pending ? " " + pending : " Нових виборів немає.");
    else countEl.textContent = pending || "Вибрано: 0.";
  }
  function showSummary(text) {
    // Короткий підсумок - у закріпленій панелі (завжди видно); повний перелік - за кнопкою «Подробиці».
    lastSummary = text;
    if (linksEl) linksEl.hidden = false;
    updateCount();
  }

  // ---------------------------------------------------------------- положення сторінки під час оновлення карток
  // Після збереження картки груп стають нижчими. Щоб користувачка лишилася там само, перед змінами запам'ятовується
  // група, з якої починається видима частина сторінки, а після змін сторінка зсувається на різницю її положення.
  // Вбудоване «прив'язування прокрутки» браузера для форми вимкнено в CSS (overflow-anchor), щоб не було подвійної
  // поправки; у браузерах без нього (Safari) працює те саме.
  function headerBottom() {
    var h = document.querySelector(".sl-header");
    return h ? Math.max(0, h.getBoundingClientRect().bottom) : 0;
  }
  function keepPosition(change) {
    var top = headerBottom(), anchor = null, covering = null;
    var groups = document.querySelectorAll("[data-group]");
    for (var i = 0; i < groups.length; i++) {
      var r = groups[i].getBoundingClientRect();
      if (r.top >= top - 1) { anchor = groups[i]; break; }       // перша група, що починається у видимій частині
      if (r.bottom > top) covering = groups[i];                  // група, що перекриває верх видимої частини
    }
    var el = anchor || covering;
    var before = el ? el.getBoundingClientRect().top : 0;
    change();
    if (!el || !el.isConnected) return;
    // група, що вже починалася вище видимої частини, після змін показується від свого початку під шапкою
    var target = anchor ? before : top + 8;
    var delta = el.getBoundingClientRect().top - target;
    if (Math.abs(delta) > 1) window.scrollBy(0, delta);
  }
  function setGroupState(group) {
    var box = group.querySelector("[data-pick]");
    var label = group.querySelector("[data-pick-label]");
    var state = group.querySelector("[data-group-choice]");
    if (!box || !state) return;
    state.classList.toggle("is-selected", box.checked);
    state.classList.toggle("is-unselected", !box.checked);
    label.textContent = box.checked ? "Вибрано для збереження" : "Не вибрано для збереження";
    label.classList.toggle("is-selected", box.checked);
    group.querySelectorAll("[data-choice-root]").forEach(syncChoice);
  }
  if (batch) {
    batch.addEventListener("change", function (e) {
      var group = e.target.closest("[data-group]");
      if (!group) return;
      if (e.target.matches("[data-choice-radio]")) showDetail(e.target.closest("[data-choice-option]"));
      if (e.target.matches("[data-choice-radio]") && e.target.name.indexOf("choice_") === 0) {
        var option = e.target.closest(".sl-choice-option");
        var preview = group.querySelector("[data-choice-preview]");
        preview.innerHTML = option.querySelector("[data-choice-thumbs]").innerHTML;
        group.querySelector("[data-choice-caption]").textContent = option.querySelector(".sl-choice-title").textContent;
        var pick = group.querySelector("[data-pick]");
        if (pick) pick.checked = true;     // вибір варіанта - намір зберегти; позначку можна зняти
      }
      if (e.target.matches("[data-replace-consent]")) {
        group.querySelector("[data-replace-submit]").disabled = !e.target.checked;
      }
      setGroupState(group);
      updateCount();
    });
    batch.addEventListener("submit", function (e) {
      e.preventDefault();
      var picks = picked();
      if (saving || !picks.length) return;          // захист від подвійного натискання й порожнього запиту
      saving = true;
      updateCount();
      var data = new FormData();
      data.append("csrfmiddlewaretoken", csrf(batch));
      picks.forEach(function (box) {
        var uid = box.value;
        var radio = batch.querySelector('[name="choice_' + uid + '"]:checked');
        if (!radio) return;
        data.append("pick", uid);
        data.append("choice_" + uid, radio.value);
      });
      post(batch.action, data, batch).then(function (res) {
        saving = false;
        showResult(res);
      }).catch(function () {
        // Відповідь не надійшла: запит міг дійти до сервера, тож не стверджуємо, що нічого не збережено.
        saving = false;
        showSummary("Відповідь сервера не надійшла: частину образів могло бути збережено.");
        var box = batch.querySelector("[data-batch-result]");
        box.innerHTML = "";
        var p = document.createElement("p");
        p.className = "text-danger mb-1";
        p.textContent = "Відповідь сервера не надійшла. Частину образів могло бути збережено. Перевірте стан, " +
                        "перш ніж зберігати ще раз (повторне збереження вже збереженого образу нічого не змінює).";
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-sm btn-outline-secondary";
        btn.textContent = "Перевірити стан підтверджень";
        btn.setAttribute("data-status-check", "");
        box.appendChild(p);
        box.appendChild(btn);
      }).then(function () { saving = false; updateCount(); });
    });
    batch.addEventListener("click", function (e) {
      if (e.target.closest("[data-batch-details]")) {        // повний перелік - лише за явною дією
        var result = batch.querySelector("[data-batch-result]");
        result.scrollIntoView({block: "start"});
        result.focus({preventScroll: true});
        return;
      }
      var view = e.target.closest("[data-choice-view]");
      if (view) { showDetail(view.closest("[data-choice-option]"), true); return; }
      var cancelOpen = e.target.closest("[data-cancel-open]");
      if (cancelOpen) { e.preventDefault(); openCancel(cancelOpen); return; }
      var cancelClose = e.target.closest("[data-cancel-close]");
      if (cancelClose) { cancelClose.closest("[data-cancel-box]").hidden = true; return; }
      var cancelSend = e.target.closest("[data-cancel-confirm]");
      if (cancelSend) { sendCancel(cancelSend); return; }
      var rerun = e.target.closest("[data-group-rerun]");
      if (rerun) { sendRerun(rerun); return; }
      var refine = e.target.closest("[data-refine-submit]");
      if (refine) { sendRefine(refine); return; }
      var open = e.target.closest("[data-replace-open]");
      if (open) { openReplace(open); return; }
      var close = e.target.closest("[data-replace-close]");
      if (close) { close.closest("[data-replace-box]").innerHTML = ""; return; }
      var send = e.target.closest("[data-replace-submit]");
      if (send) { sendReplace(send); return; }
      var check = e.target.closest("[data-status-check]");
      if (check) {
        check.disabled = true;
        check.textContent = "Перевіряю…";
        refreshStatus(function (ok) {
          check.disabled = false;
          check.textContent = "Перевірити стан підтверджень";
          var note = document.createElement("p");
          note.className = "small mb-0";
          note.textContent = ok ? "Стан оновлено: збережені образи позначено як «Підтверджено й збережено». Інші вибрані образи можна зберегти ще раз."
                                : "Сервер і зараз не відповідає. Спробуйте пізніше.";
          check.parentNode.appendChild(note);
        });
      }
    });
  }

  // ---------------------------------------------------------------- перегляд варіанта (без зміни вибору)
  // Спільна панель групи показує назву, «Дошку образу» (data-board-open - дані саме цього варіанта) і пояснення
  // варіанта, для якого натиснуто «Показати деталі»; після зміни вибору - вибраного. Вибору й збереження не торкається.
  // Стани рядків розділено: is-previewed (деталі в панелі) - лише один рядок; is-chosen (кружечок) - лише один рядок;
  // решта рядків без виділення.
  function chosenText(root) {
    var option = root.querySelector("[data-choice-option]");
    if (option && option.hasAttribute("data-replace-mode")) return "вибрано для заміни";
    var group = root.closest("[data-group]");
    var pick = group ? group.querySelector("[data-pick]") : null;
    return pick && pick.checked ? "вибрано для збереження" : "вибрано";
  }
  function syncChoice(root) {
    if (!root) return;
    var text = chosenText(root), previewed = null;
    root.querySelectorAll("[data-choice-option]").forEach(function (o) {
      var radio = o.querySelector("[data-choice-radio]");
      var on = !!(radio && radio.checked);
      o.classList.toggle("is-chosen", on);
      var tag = o.querySelector("[data-tag-chosen]");
      if (tag) {
        tag.hidden = !on;
        var t = tag.querySelector("[data-tag-chosen-text]");
        if (t) t.textContent = text;
      }
      if (o.classList.contains("is-previewed")) previewed = o;
    });
    var state = root.querySelector("[data-detail-state]");
    if (state && previewed) {
      var chosen = previewed.classList.contains("is-chosen");
      state.textContent = chosen ? text : "лише перегляд, не вибрано";
      state.classList.toggle("is-chosen", chosen);
    }
  }
  function showDetail(option, scroll) {
    if (!option) return;
    var root = option.closest("[data-choice-root]");
    var detail = root ? root.querySelector("[data-choice-detail]") : null;
    if (!detail) return;
    detail.querySelector("[data-detail-title]").textContent = option.querySelector(".sl-choice-title").textContent;
    var board = detail.querySelector("[data-detail-board]");
    if (board) board.setAttribute("data-board-open", option.dataset.boardId);
    var notes = option.querySelector("template[data-choice-notes]");
    var html = notes ? notes.innerHTML.trim() : "";
    detail.querySelector("[data-detail-notes]").innerHTML = html;      // шаблон сервера з автоекрануванням
    detail.querySelector("[data-detail-why]").hidden = !html;
    root.querySelectorAll("[data-choice-option]").forEach(function (o) {
      var on = o === option;
      o.classList.toggle("is-previewed", on);
      var tag = o.querySelector("[data-tag-viewing]");
      if (tag) tag.hidden = !on;
      var b = o.querySelector("[data-choice-view]");
      if (b) b.setAttribute("aria-pressed", on ? "true" : "false");
    });
    syncChoice(root);
    if (scroll) detail.scrollIntoView({block: "nearest"});
  }

  // ---------------------------------------------------------------- скасування підтвердження на місці
  // Без переходу на іншу сторінку: невибрані варіанти інших груп лишаються. Сервер скасовує лише план цього
  // номера й лише власника; новий підбір групи - тільки окремою кнопкою (нічого не зберігає).
  function openCancel(link) {
    var box = link.closest("[data-group-confirmed]").querySelector("[data-cancel-box]");
    box.hidden = false;
    box.querySelector("[data-cancel-status]").textContent = "";
    box.querySelector("[data-cancel-confirm]").focus();
  }
  function sendCancel(btn) {
    var confirmed = btn.closest("[data-group-confirmed]");
    var status = confirmed.querySelector("[data-cancel-status]");
    var url = confirmed.querySelector("[data-cancel-open]").dataset.cancelOpen;
    if (btn.disabled) return;
    btn.disabled = true;
    status.textContent = "Скасовую…";
    var data = new FormData();
    data.append("csrfmiddlewaretoken", csrf(batch));
    fetch(url, {method: "POST", credentials: "same-origin", body: data,
                headers: {"X-Requested-With": "fetch", "X-CSRFToken": csrf(batch)}})
      .then(function (r) {
        return r.json().catch(function () { return {ok: false, message: "Помилка сервера (" + r.status + ")."}; });
      })
      .then(function (res) {
        if (!res.ok) {
          status.textContent = "Не скасовано: " + res.message;
          btn.disabled = false;
          return;
        }
        keepPosition(function () {
          var box = document.createElement("div");
          box.className = "sl-group-state is-cancelled";
          box.setAttribute("data-group-cancelled", "");
          var p = document.createElement("p");
          p.className = "small mb-1";
          p.textContent = res.message + " Інші образи й вибори на сторінці не змінено.";
          var again = document.createElement("button");
          again.type = "button";
          again.className = "btn btn-sm btn-outline-primary";
          again.setAttribute("data-group-rerun", "");
          again.dataset.url = res.rerun;
          again.textContent = "Підібрати образи для цієї групи";
          var st = document.createElement("p");
          st.className = "small mb-0";
          st.setAttribute("data-rerun-status", "");
          st.setAttribute("role", "status");
          box.appendChild(p); box.appendChild(again); box.appendChild(st);
          confirmed.replaceWith(box);
        });
      })
      .catch(function () {
        status.textContent = "Відповідь сервера не надійшла; скасування могло відбутися. ";
        var b = document.createElement("button");
        b.type = "button"; b.className = "btn btn-sm btn-link p-0"; b.textContent = "Перевірити стан підтверджень";
        b.setAttribute("data-status-check", "");
        status.appendChild(b);
        btn.disabled = false;
      });
  }
  function sendRerun(btn) {
    // Повторний підбір лише цієї групи (той самий фрагмент refine, що й для побажань, без побажання).
    var group = btn.closest("[data-group]");
    var status = group.querySelector("[data-rerun-status]");
    if (btn.disabled) return;
    btn.disabled = true;
    status.textContent = "Підбираю образи лише для цієї групи подій…";
    fetch(btn.dataset.url, {credentials: "same-origin", cache: "no-store", headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { if (!r.ok) throw new Error(String(r.status)); return r.text(); })
      .then(function (html) {
        var holder = document.createElement("div");
        holder.innerHTML = html;            // фрагмент сервера: шаблон Django з автоекрануванням
        var card = holder.querySelector("[data-group]");
        if (!card || card.dataset.slot !== group.dataset.slot || card.dataset.day !== group.dataset.day) {
          status.textContent = (holder.textContent || "").trim() || "Цю групу подій зараз не знайдено.";
          btn.disabled = false;
          return;
        }
        keepPosition(function () { group.replaceWith(card); });
        fillPrefSelects(card);
        updateCount();
      })
      .catch(function () {
        status.textContent = "Не вдалося підібрати образи. Спробуйте ще раз або натисніть «Підібрати образи для непідтверджених груп».";
        btn.disabled = false;
      });
  }

  // ---------------------------------------------------------------- побажання до образу (одна група)
  var prefTemplate = document.getElementById("planner-pref-items");
  function fillPrefSelects(root) {
    if (!prefTemplate || !root) return;
    root.querySelectorAll("[data-pref-panel][open] select[data-pref-items]").forEach(function (sel) {
      if (sel.options.length > 1) return;
      sel.appendChild(prefTemplate.content.cloneNode(true));
      if (sel.dataset.selected) sel.value = sel.dataset.selected;
    });
  }
  document.addEventListener("toggle", function (e) {      // toggle не спливає - слухаємо на етапі перехоплення
    if (e.target.matches && e.target.matches("[data-pref-panel]")) fillPrefSelects(e.target.parentNode);
  }, true);
  function sendRefine(btn) {
    var panel = btn.closest("[data-pref-panel]");
    var group = btn.closest("[data-group]");
    var status = panel.querySelector("[data-refine-status]");
    var replaceMode = btn.dataset.url.indexOf("replace=") !== -1;
    if (btn.disabled) return;
    var params = [];
    panel.querySelectorAll("select[data-pref-base], select[data-pref-items]").forEach(function (sel) {
      if (sel.value) params.push(encodeURIComponent(sel.name) + "=" + encodeURIComponent(sel.value));
    });
    btn.disabled = true;
    status.className = "small col-12 mb-0";
    status.textContent = "Підбираю образи лише для цієї групи подій…";
    fetch(btn.dataset.url + (params.length ? "&" + params.join("&") : ""),
          {credentials: "same-origin", cache: "no-store", headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { if (!r.ok) throw new Error(String(r.status)); return r.text(); })
      .then(function (html) {
        var holder = document.createElement("div");
        holder.innerHTML = html;            // фрагмент сервера: шаблон Django з автоекрануванням
        if (replaceMode) {
          var panelNew = holder.querySelector("[data-replace-panel]");
          var box = group.querySelector("[data-replace-box]");
          if (!panelNew || !box) throw new Error("no panel");
          box.innerHTML = "";
          box.appendChild(panelNew);
          fillPrefSelects(box);
          return;
        }
        var card = holder.querySelector("[data-group]");
        if (!card || card.dataset.slot !== group.dataset.slot || card.dataset.day !== group.dataset.day) {
          // група зникла (події змінилися): попередні варіанти лишаються, але збереження їх перевірить і відхилить
          status.className = "small col-12 mb-0 text-danger";
          status.textContent = (holder.textContent || "").trim() || "Цю групу подій зараз не знайдено.";
          btn.disabled = false;
          return;
        }
        group.replaceWith(card);              // лише ця група: інші галочки й вибір не змінюються
        fillPrefSelects(card);
        var st = card.querySelector("[data-refine-status]");
        if (st) {
          st.textContent = card.querySelector("[data-pick]")
            ? "Варіанти цієї групи оновлено. Виберіть образ і позначте «Зберегти цей образ»; інші групи не змінено."
            : "Варіанти цієї групи оновлено; інші групи не змінено.";
        }
        updateCount();
      })
      .catch(function () {
        status.className = "small col-12 mb-0 text-danger";
        status.textContent = "Не вдалося підібрати образи з побажанням. Попередні варіанти цієї групи лишилися без змін.";
        btn.disabled = false;
      });
  }

  function groupBy(day, slot) {
    return document.querySelector('[data-group][data-day="' + day + '"][data-slot="' + slot + '"]');
  }
  function showConfirmed(group, html) {
    // Картка групи стає «підтверджено»: галочки й варіанти прибираються, у форму вона більше не потрапляє.
    var keep = group.querySelector("p");
    group.innerHTML = "";
    if (keep) group.appendChild(keep);
    var holder = document.createElement("div");
    holder.innerHTML = html;
    while (holder.firstChild) group.appendChild(holder.firstChild);
  }
  function showResult(res) {
    // Сторінка не прокручується до переліку: картки оновлюються на місці з поправкою положення (keepPosition),
    // короткий підсумок - у закріпленій панелі, повний перелік - нижче, за кнопкою «Подробиці».
    var box = batch.querySelector("[data-batch-result]");
    var list = document.createElement("ul");
    list.className = "small mb-0";
    keepPosition(function () {
      res.results.forEach(function (r) {
        var li = document.createElement("li");
        li.className = r.ok ? "text-success" : "text-danger";
        li.textContent = r.label + ": " + r.message;
        list.appendChild(li);
        var group = r.day ? groupBy(r.day, r.slot) : null;
        if (group && r.html) showConfirmed(group, r.html);       // збережено, уже було або інший підтверджений
        if (group && !r.ok && !r.html) {
          var note = document.createElement("p");
          note.className = "small text-danger mb-0";
          note.textContent = "Не збережено: " + r.message;
          group.appendChild(note);
          var pick = group.querySelector("[data-pick]");
          if (pick) { pick.checked = false; setGroupState(group); }
        }
      });
      box.innerHTML = "";
      var head = document.createElement("p");
      head.className = "mb-1";
      var strong = document.createElement("strong");
      strong.textContent = res.summary;
      head.appendChild(strong);
      box.appendChild(head);
      box.appendChild(list);
    });
    showSummary(res.summary);
  }
  function openReplace(btn) {
    var target = btn.closest("[data-group-confirmed]").querySelector("[data-replace-box]");
    target.textContent = "Підбираю варіанти для заміни…";
    btn.disabled = true;
    fetch(btn.dataset.replaceOpen, {credentials: "same-origin", cache: "no-store", headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { if (!r.ok) throw new Error(); return r.text(); })
      .then(function (html) {
        var holder = document.createElement("div");
        holder.innerHTML = html;
        var panel = holder.querySelector("[data-replace-panel]");
        target.innerHTML = "";
        if (panel) target.appendChild(panel);
        fillPrefSelects(target);
      })
      .catch(function () { target.textContent = "Не вдалося підібрати варіанти. Спробуйте на сторінці дня."; })
      .then(function () { btn.disabled = false; });
  }
  function sendReplace(btn) {
    var panel = btn.closest("[data-replace-panel]");
    var group = btn.closest("[data-group]");
    var consent = panel.querySelector("[data-replace-consent]");
    var radio = panel.querySelector("[data-choice-radio]:checked");
    var status = panel.querySelector("[data-replace-status]");
    if (!consent.checked || !radio || btn.disabled) return;
    btn.disabled = true;
    status.textContent = "Замінюю…";
    var data = new FormData();
    data.append("csrfmiddlewaretoken", csrf(batch));
    data.append("token", radio.value);
    data.append("replace", panel.querySelector("[data-replace-plan]").value);
    data.append("replace_ok", "1");
    post(batch.action, data, batch).then(function (res) {
      var r = res.results[0];
      if (r && r.ok && r.html) { keepPosition(function () { showConfirmed(group, r.html); }); }
      else { status.textContent = "Не замінено: " + (r ? r.message : "невідома помилка") + ""; btn.disabled = false; }
      showResult(res);
    }).catch(function () {
      status.textContent = "Відповідь сервера не надійшла; заміну могло бути виконано. Натисніть «Перевірити стан підтверджень» унизу сторінки.";
      var box = batch.querySelector("[data-batch-result]");
      if (!box.querySelector("[data-status-check]")) {
        var b2 = document.createElement("button");
        b2.type = "button"; b2.className = "btn btn-sm btn-outline-secondary"; b2.textContent = "Перевірити стан підтверджень";
        b2.setAttribute("data-status-check", "");
        box.appendChild(b2);
      }
      btn.disabled = false;
    });
  }

  // ---------------------------------------------------------------- сторінка дня: підтвердження без переходів назад
  var dayPage = document.querySelector("[data-planner-daypage]");
  if (dayPage) {
    dropRunParam();
    // «Підібрати інший» для підтвердженого образу: варіанти лише для цієї групи (фрагмент replace=<слот>) у панелі
    // під її карткою. Інші групи, показана рекомендація дня і вибір у ній не змінюються; без скрипта посилання веде на
    // сторінку дня з підбором лише цього слота.
    document.addEventListener("click", function (e) {
      var open = e.target.closest("[data-day-replace]");
      if (open) { e.preventDefault(); openDayReplace(open); return; }
      var card = e.target.closest("[data-plan-card]");
      if (!card) return;
      var view = e.target.closest("[data-choice-view]");
      if (view) { showDetail(view.closest("[data-choice-option]"), true); return; }
      var close = e.target.closest("[data-replace-close]");
      if (close) { card.querySelector("[data-replace-box]").innerHTML = ""; return; }
      var send = e.target.closest("[data-replace-submit]");
      if (send) { sendDayReplace(send, card); return; }
      var refine = e.target.closest("[data-refine-submit]");
      if (refine) { sendRefine(refine); return; }
    });
    document.addEventListener("change", function (e) {
      var card = e.target.closest("[data-plan-card]");
      if (!card) return;
      if (e.target.matches("[data-choice-radio]")) showDetail(e.target.closest("[data-choice-option]"));
      if (e.target.matches("[data-replace-consent]")) {
        card.querySelector("[data-replace-submit]").disabled = !e.target.checked;
      }
    });
    document.addEventListener("submit", function (e) {
      var formEl = e.target.closest("[data-confirm-form]");
      if (!formEl) return;
      e.preventDefault();
      var btn = formEl.querySelector('button[type="submit"]');
      if (btn.disabled) return;
      btn.disabled = true;
      var status = formEl.querySelector("[data-confirm-status]");
      status.textContent = "Зберігаю…";
      post(formEl.action, new FormData(formEl), formEl).then(function (res) {
        var r = res.results[0];
        if (r && r.ok) {
          // GET-сторінка дня замість поточного запису історії: «Назад» не повертає до старих кнопок
          window.location.replace(formEl.querySelector('[name="next"]').value + (r.plan ? "#plan-" + r.plan : ""));
        } else {
          status.textContent = "Не збережено: " + (r ? r.message : res.summary);
          btn.disabled = false;
        }
      }).catch(function () {
        // Відповідь не надійшла: образ міг бути збережений. Перевірка стану - без нового підбору й без POST.
        status.textContent = "Відповідь сервера не надійшла; образ могло бути збережено. ";
        var link = document.createElement("a");
        link.href = formEl.querySelector('[name="next"]').value;
        link.textContent = "Перевірити стан дня";
        status.appendChild(link);
        btn.disabled = false;
      });
    });
  }

  function openDayReplace(link) {
    var card = link.closest("[data-plan-card]");
    var target = card.querySelector("[data-replace-box]");
    if (link.getAttribute("aria-disabled") === "true") return;
    link.setAttribute("aria-disabled", "true");
    target.textContent = "Підбираю варіанти лише для цієї групи…";
    fetch(link.dataset.dayReplace, {credentials: "same-origin", cache: "no-store", headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { if (!r.ok) throw new Error(String(r.status)); return r.text(); })
      .then(function (html) {
        var holder = document.createElement("div");
        holder.innerHTML = html;            // фрагмент сервера: шаблон Django з автоекрануванням
        var panel = holder.querySelector("[data-replace-panel]");
        target.innerHTML = "";
        if (panel) { target.appendChild(panel); fillPrefSelects(target); }
        else target.textContent = (holder.textContent || "").trim() || "Варіантів для заміни зараз немає.";
      })
      .catch(function () { target.textContent = "Не вдалося підібрати варіанти. Спробуйте ще раз."; })
      .then(function () { link.removeAttribute("aria-disabled"); });
  }
  function sendDayReplace(btn, card) {
    // Заміна лише цього плану; картка оновлюється на місці, показана рекомендація дня лишається.
    var panel = btn.closest("[data-replace-panel]");
    var consent = panel.querySelector("[data-replace-consent]");
    var radio = panel.querySelector("[data-choice-radio]:checked");
    var status = panel.querySelector("[data-replace-status]");
    if (!consent.checked || !radio || btn.disabled) return;
    btn.disabled = true;
    status.textContent = "Замінюю…";
    var data = new FormData();
    data.append("csrfmiddlewaretoken", csrf(panel));
    data.append("token", radio.value);
    data.append("replace", panel.querySelector("[data-replace-plan]").value);
    data.append("replace_ok", "1");
    data.append("view", "day");
    post(panel.dataset.confirmUrl, data, panel).then(function (res) {
      var r = res.results[0];
      if (!(r && r.ok && r.card_html)) {
        status.textContent = "Не замінено: " + (r ? r.message : res.summary);
        btn.disabled = false;
        return;
      }
      var holder = document.createElement("div");
      holder.innerHTML = r.card_html;       // шаблон сервера з автоекрануванням
      var fresh = holder.querySelector("[data-plan-card]");
      card.replaceWith(fresh);
      var note = document.createElement("p");
      note.className = "small text-success mb-0 mt-2";
      note.setAttribute("role", "status");
      note.textContent = "Образ замінено. Інші групи й показані варіанти не змінено.";
      fresh.querySelector(".sl-card-body").appendChild(note);
      // стан сторінки: номер плану цього слота (для перевірки після «Назад») і форми заміни в показаній рекомендації
      var plans = (dayPage.dataset.plans || "").split(",").filter(Boolean).map(function (x) {
        var parts = x.split(":");
        return parts[0] === fresh.dataset.slot ? [parts[0], fresh.dataset.plan, fresh.dataset.state].join(":") : x;
      });
      dayPage.dataset.plans = plans.join(",");
      document.querySelectorAll('[data-day-group][data-slot="' + fresh.dataset.slot + '"] input[name="replace"]').forEach(function (inp) {
        inp.value = fresh.dataset.plan;
      });
    }).catch(function () {
      status.textContent = "Відповідь сервера не надійшла; заміну могло бути виконано. ";
      var link = document.createElement("a");
      link.href = window.location.pathname;
      link.textContent = "Перевірити стан дня";
      status.appendChild(link);
      btn.disabled = false;
    });
  }

  // ---------------------------------------------------------------- повернення кнопкою «Назад»
  // Якщо браузер відновив сторінку з кешу (back-forward cache або HTTP-кеш під час переходу історією), запитуємо
  // лише стан підтверджень (без моделі C і погоди) і оновлюємо картки або показуємо попередження. Сторінка не
  // перезавантажується - циклів немає.
  function fromHistory() {
    try {
      var nav = performance.getEntriesByType("navigation")[0];
      return !!nav && nav.type === "back_forward";      // сторінку могли взяти з HTTP-кешу браузера
    } catch (err) { return false; }
  }
  // Стан підтверджень з сервера (лише БД): оновлює картки сторінки плану або показує попередження на сторінці дня.
  // Порівнюється і номер плану, і стан актуальності: склад міг не змінитися, а стан - оновитися.
  function refreshStatus(done) {
    var holder = batch || dayPage;
    if (!holder) return;
    var dayList = batch ? Array.prototype.slice.call(document.querySelectorAll("[data-planner-queue-day]")).map(function (d) { return d.dataset.day; })
                        : [dayPage.dataset.day];
    var url = holder.dataset.statusUrl + "?" + dayList.map(function (d) { return "day=" + encodeURIComponent(d); }).join("&");
    fetch(url, {credentials: "same-origin", cache: "no-store", headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { if (!r.ok) throw new Error(); return r.json(); })
      .then(function (res) {
        if (batch) {
          keepPosition(function () {
            document.querySelectorAll("[data-group]").forEach(function (group) {
              var st = (res.days[group.dataset.day] || {})[group.dataset.slot];
              var shown = group.querySelector("[data-group-confirmed]");
              var shownKey = shown ? shown.dataset.plan + ":" + shown.dataset.state : "";
              if (st && String(st.plan) + ":" + st.state !== shownKey) showConfirmed(group, st.html);
              else if (!st && shown) {
                shown.innerHTML = '<p class="small text-danger mb-0">Підтвердження цього образу скасовано. Щоб вибрати образ, натисніть «Підібрати образи для непідтверджених груп».</p>';
              }
            });
          });
          updateCount();
        } else {
          var cur = res.days[dayPage.dataset.day] || {};
          var key = function (withState) {
            return Object.keys(cur).sort().map(function (slot) {
              return slot + ":" + cur[slot].plan + (withState ? ":" + cur[slot].state : ""); }).join(",");
          };
          var was = (dayPage.dataset.plans || "").split(",").filter(Boolean).sort();
          var wasPlans = was.map(function (x) { return x.split(":").slice(0, 2).join(":"); }).join(",");
          if (key(false) !== wasPlans) {          // інший склад підтверджень: старі кнопки вимикаються
            dayPage.querySelector("[data-stale-note]").hidden = false;
            document.querySelectorAll("[data-confirm-form] button").forEach(function (b) { b.disabled = true; });
          } else if (key(true) !== was.join(",")) {   // той самий план, але оновився стан актуальності
            dayPage.querySelector("[data-state-note]").hidden = false;
          }
        }
        if (done) done(true);
      })
      .catch(function () { if (done) done(false); });
  }
// Після повернення «Назад» із кешованої копії календар перезавантажується для отримання актуальних даних БД,
// без запуску моделі C та запиту погоди. Перевірка типу навігації (back_forward, reload) запобігає
// циклічному перезавантаженню та повторному завантаженню щойно отриманої від сервера сторінки.
  var periodPage = document.querySelector("[data-planner-period]");
  function fromHttpCache() {
    try {
      var nav = performance.getEntriesByType("navigation")[0];
      return !!nav && nav.type === "back_forward" && nav.transferSize === 0;
    } catch (err) { return false; }
  }
  window.addEventListener("pageshow", function (e) {
    if (periodPage) {
      if (e.persisted || fromHttpCache()) window.location.reload();
      return;
    }
    if (e.persisted || fromHistory()) refreshStatus();
  });
})();
