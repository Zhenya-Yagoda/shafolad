/* ШафоЛад: автоматизоване оцифрування на сторінці «Додати річ».
   Скрипт надсилає вибране фото на аналіз, показує порівняння «до / після» видалення фону й підставляє у форму
   запропоновані підкатегорію та колір. Остаточні значення користувач перевіряє сам перед збереженням.
   Без цього скрипту (або в браузері без fetch) форма працює як звичайне ручне додавання. */
(function () {
  "use strict";
  var box = document.querySelector("[data-analyze]");
  if (!box || !window.fetch || !window.FormData) return;
  var form = box.closest("form");
  var fileInput = form.querySelector('input[type="file"][name="original_image"]');
  var tokenInput = form.querySelector('input[name="analysis_token"]');
  var button = box.querySelector("[data-analyze-button]");
  var status = box.querySelector("[data-analyze-status]");
  var compare = box.querySelector("[data-analyze-compare]");
  var imgOriginal = box.querySelector("[data-analyze-original]");
  var imgProcessed = box.querySelector("[data-analyze-processed]");
  var processedBox = box.querySelector("[data-analyze-processed-box]");
  var useProcessedBox = box.querySelector("[data-use-processed-box]");
  var useProcessed = form.querySelector('input[name="use_processed"]');
  var notes = box.querySelector("[data-analyze-notes]");
  // Назви підкатегорій і кольорів за id: сервер повертає лише id, а кнопки варіантів показують назви.
  var names = JSON.parse(document.getElementById("reference-names").textContent);
  var selects = { subcategory: form.querySelector("#id_subcategory"), color: form.querySelector("#id_color") };
  var suggestBoxes = {
    subcategory: form.querySelector('[data-suggest="subcategory"]'),
    color: form.querySelector('[data-suggest="color"]')
  };
  box.hidden = false;           // блок аналізу показується лише тоді, коли скрипт працює

  // Форму повернуто з помилкою після аналізу: показуємо вже оброблене фото.
  if (tokenInput.value) {
    var base = box.getAttribute("data-image-url").replace("TOKEN", tokenInput.value);
    imgOriginal.src = base.replace("KIND", "original");
    compare.hidden = false;
    imgProcessed.onload = function () { processedBox.hidden = false; useProcessedBox.hidden = false; };
    imgProcessed.onerror = function () { useProcessed.checked = false; };
    imgProcessed.src = base.replace("KIND", "processed");
    setStatus("Фото вже проаналізовано. Повторно вибирати файл не потрібно.", "ok");
  }

  function setStatus(text, kind) {
    status.textContent = text || "";
    status.className = "sl-analyze-status" + (kind ? " is-" + kind : "");
  }

  function reset() {
    tokenInput.value = "";
    compare.hidden = true;
    processedBox.hidden = true;
    useProcessedBox.hidden = true;
    notes.innerHTML = "";
    Object.keys(suggestBoxes).forEach(function (k) { suggestBoxes[k].hidden = true; suggestBoxes[k].innerHTML = ""; });
    setStatus("");
  }

  // Вибирає значення у списку форми й повідомляє інші скрипти сторінки про зміну
  // (наприклад, після вибору підкатегорії форма показує її категорію та типові сезони).
  function choose(kind, id) {
    var select = selects[kind];
    if (!select) return;
    select.value = String(id);
    select.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function label(kind, id) {
    var table = kind === "subcategory" ? names.subcategories : names.colors;
    return table[String(id)] || "";
  }

  // Показує пропозицію моделі: якщо є suggested_id, значення одразу підставляється у форму, а решта варіантів
  // стає кнопками; якщо модель не впевнена, у форму нічого не підставляється - лише кнопки варіантів.
  function renderSuggestion(kind, data, sourceText) {
    var target = suggestBoxes[kind];
    target.innerHTML = "";
    if (!data || !data.ranked_ids || !data.ranked_ids.length) { target.hidden = true; return; }
    var head = document.createElement("p");
    var others = data.ranked_ids;
    if (data.suggested_id) {
      choose(kind, data.suggested_id);
      head.textContent = sourceText + ": " + label(kind, data.suggested_id) + ". Перевірте та за потреби змініть.";
      others = data.ranked_ids.filter(function (id) { return id !== data.suggested_id; });
    } else {
      head.textContent = data.message || "Модель не впевнена. Оберіть один із варіантів або вручну.";
    }
    target.appendChild(head);
    if (others.length) {
      var row = document.createElement("div");
      row.className = "sl-suggest-options";
      var caption = document.createElement("span");
      caption.textContent = data.suggested_id ? "Інші варіанти:" : "Можливі варіанти:";
      row.appendChild(caption);
      others.forEach(function (id) {
        var b = document.createElement("button");
        b.type = "button";
        b.className = "btn btn-sm btn-outline-secondary";
        b.textContent = label(kind, id);
        b.addEventListener("click", function () { choose(kind, id); });
        row.appendChild(b);
      });
      target.appendChild(row);
    }
    target.hidden = false;
  }

  function addNote(text) {
    if (!text) return;
    var li = document.createElement("li");
    li.textContent = text;
    notes.appendChild(li);
  }

  fileInput.addEventListener("change", function () {
    reset();
    button.disabled = !(fileInput.files && fileInput.files.length);
  });

  button.addEventListener("click", function () {
    if (!fileInput.files || !fileInput.files.length) return;
    reset();
    button.disabled = true;
    box.setAttribute("aria-busy", "true");
    setStatus("Обробка фото... Перший запуск після старту сервера триває довше: моделі завантажуються в пам'ять.", "busy");
    // Фото надсилається на аналіз окремо від форми; предмет на цьому етапі не створюється.
    var data = new FormData();
    data.append("original_image", fileInput.files[0]);
    data.append("csrfmiddlewaretoken", form.querySelector('input[name="csrfmiddlewaretoken"]').value);
    fetch(box.getAttribute("data-url"), { method: "POST", body: data, credentials: "same-origin" })
      .then(function (r) { return r.json().catch(function () { return { ok: false }; }); })
      .then(function (res) {
        if (!res.ok) {
          setStatus((res.message || "Не вдалося проаналізувати фото.") + " Заповніть характеристики вручну.", "error");
          return;
        }
        // Токен тимчасових результатів: під час збереження сервер візьме фото з них.
        tokenInput.value = res.token;
        imgOriginal.src = res.original_url;
        compare.hidden = false;
        if (res.processed_url) {
          imgProcessed.src = res.processed_url;
          processedBox.hidden = false;
          useProcessedBox.hidden = false;
          useProcessed.checked = true;
        } else {
          useProcessed.checked = false;
        }
        var bg = res.background || {}, sub = res.subcategory || {}, col = res.color || {};
        if (bg.status !== "ok") addNote("Фон: " + bg.message);
        if (sub.status === "ok" || sub.status === "uncertain") {
          renderSuggestion("subcategory", sub, "Запропоновано за фото");
        } else {
          addNote("Підкатегорія: " + sub.message);
        }
        if (col.status === "ok") {
          renderSuggestion("color", col, "Запропоновано за кольором пікселів предмета");
        } else {
          addNote("Колір: " + col.message);
        }
        var anyOk = bg.status === "ok" || sub.status === "ok" || sub.status === "uncertain" || col.status === "ok";
        setStatus(anyOk ? "Готово. Перевірте запропоновані значення перед збереженням."
                        : "Автоматичне визначення недоступне. Заповніть характеристики вручну.",
                  anyOk ? "ok" : "error");
      })
      .catch(function () {
        setStatus("Немає зв'язку із сервером. Заповніть характеристики вручну.", "error");
      })
      .finally(function () {
        button.disabled = false;
        box.removeAttribute("aria-busy");
      });
  });

  // Після аналізу фото вже є на сервері: файл повторно не надсилається.
  form.addEventListener("submit", function () {
    if (tokenInput.value) fileInput.disabled = true;
  });
  // Повернення на сторінку кнопкою «Назад» відновлює поле вибору файлу.
  window.addEventListener("pageshow", function () { fileInput.disabled = false; });
})();
