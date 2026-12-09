/* Дошка образу «ШафоЛаду» (модуль outfit_visualization).
   Лише відображення готового образу: склад, ролі й ознаку removable дає підбір; тут нічого не перераховується.
   Фото беруться з наявної адреси сайту (лише власник) і нікуди не передаються.

   Розкладка (умовні одиниці; висота полотна не менше H = 1000, ширина - за вмістом, не менше 0,62·H):
   - Один спільний масштаб k для всього образу. Кожна річ має умовні розміри ROLE / CODE (h - бажана видима висота,
     w - найбільша ширина; для взуття основна - ширина пари). Розмір фото: висота h·k, ширина за співвідношенням
     сторін видимих меж; якщо ширина перевищує w·k - зменшуються обидві (пропорції фото не змінюються).
   - Структура A: основа (top), під нею низ (верх перекриває низ на 12 % своєї висоти) і взуття; додаткові
     шари mid → outer праворуч від основи у верхній частині, кожен заходить на попередню річ приблизно на 20 % ширини.
   - Структура B: сукня чи комбінезон, під ними взуття; mid / outer біля верхньої частини праворуч, так само
     приблизно на 20 %.
   - Аксесуари (не більше трьох) - див. крок 3 у layout; на вузькому екрані - рядком під дошкою.
   - k - найбільший масштаб, за якого основна вертикаль і шари вміщуються у висоту H з полями M, але не більше
     K_MAX (якщо масштаб не задано в opts.k; див. layout). */
(function () {
  "use strict";
  if (window.SLBoard) return;                                   // кнопка є в кожній картці, скрипт - один

  // Компактний Flat Lay за шаблонами A1, A2, A3 (без сукні: 0, 1 або 2 шари понад основу) і B1, B2 (сукня чи
  // комбінезон без шарів або з ними). Полотно - за фактичним вмістом; CSS-полотно отримує те саме співвідношення W/H.
  var H = 1000, M = 34, GAP = 4, K_MAX = 8, ACC_GAP = 22;

  var ROLE = {
    top: {h: 66, w: 84}, mid: {h: 68, w: 86}, outer: {h: 72, w: 90},
    bottom: {h: 100, w: 70}, full_body: {h: 108, w: 76},
    shoes: {w: 50, h: 34, byWidth: true}
  };
  var CODE = {
    shorts: {h: 50, w: 70}, skirt: {h: 64, w: 70}, leggings: {h: 98, w: 44},
    coat: {h: 100, w: 92}, raincoat: {h: 102, w: 92}, jacket: {h: 70, w: 92}, blazer: {h: 70, w: 84},
    vest: {h: 58, w: 60}, sweater: {h: 64, w: 84}, hoodie: {h: 68, w: 86}, sweatshirt: {h: 64, w: 84},
    cardigan: {h: 68, w: 84}, dress: {h: 105, w: 80}, jumpsuit: {h: 140, w: 70},
    ankle_boots: {w: 50, h: 38, byWidth: true}, boots: {w: 48, h: 46, byWidth: true},
    sneakers: {w: 54, h: 26, byWidth: true}, sandals: {w: 50, h: 22, byWidth: true}
  };
  // Цільова мінімальна ширина взуття - 62 % ширини низу (для суцільного одягу - 85 % від цього, тобто 52,7 %).
  // Після збільшення висота обмежується 1,35 бажаної, тож ширина може лишитися меншою за цільову.
  var SHOES_MIN_SHARE = 0.62;
  var ACC = {
    headwear: {s: 34, grp: "cold"}, scarf: {s: 40, grp: "cold"}, gloves: {s: 30, grp: "cold"},
    eyewear: {s: 24, grp: "small", min: 120}, earrings: {s: 14, grp: "small", min: 100}, necklace: {s: 24, grp: "small", min: 115},
    bracelet: {s: 16, grp: "small", min: 105}, ring: {s: 12, grp: "small", min: 95}, watch: {s: 18, grp: "small", min: 105},
    bag: {s: 42, grp: "carry"}, belt: {s: 46, grp: "carry"}, "": {s: 32, grp: "carry"}
  };
  // Початковий розмір аксесуара: s·k у межах від min цього типу аксесуара (інакше ACC_MIN) до ACC_MAX, з урахуванням
  // пропорцій фото. Для групи під шарами він додатково масштабується за доступною областю (крок 3 у layout).
  var ACC_MIN = 150, ACC_MAX = 240;
  // бажані місця груп навколо образу (у поточній розкладці не використовуються)
  var SLOTS = {cold: ["upRight", "upLeft", "lowLeft", "hipRight"], small: ["upLeft", "upRight", "lowLeft", "hipRight"],
               carry: ["hipRight", "lowLeft", "upRight", "upLeft"]};

  function spec(it) {
    var base = Object.assign({}, ROLE[it.role] || {h: 60, w: 70}, CODE[it.code] || {});
    if (it.role !== "shoes") delete base.byWidth;
    return base;
  }
  // Куртка може бути короткою або майже до колін, а довжини в даних немає. Її оцінюємо за формою фото (видимі
  // межі): коротка куртка з розведеними рукавами помітно ширша за висоту (≈1,35 і більше), довга - майже
  // квадратна або вища (≈0,9 і менше). Бажана висота плавно змінюється між 62 і 98. Лише для показу.
  var LENGTH_BY_SHAPE = {jacket: {short: 62, long: 98, aShort: 1.35, aLong: 0.9, w: 98}};
  function unitSize(it) {
    var s = spec(it), a = it.aspect || 1, w, h;
    var ls = (it.role === "outer" || it.role === "mid") && LENGTH_BY_SHAPE[it.code];
    if (ls) {
      var t = Math.max(0, Math.min(1, (ls.aShort - a) / (ls.aShort - ls.aLong)));
      s = Object.assign({}, s, {h: ls.short + t * (ls.long - ls.short), w: ls.w});
    }
    if (s.byWidth) { w = s.w; h = w / a; if (h > s.h) { h = s.h; w = h * a; } }
    else { h = s.h; w = h * a; if (w > s.w) { w = s.w; h = w / a; } }
    return {w: w, h: h};
  }
  function parts(items) {
    var by = function (r) { return items.filter(function (i) { return i.role === r; }); };
    var full = by("full_body")[0];
    var layers = ["top", "mid", "outer"].map(function (r) { return by(r)[0]; }).filter(Boolean);
    return {full: full, layers: layers, bottom: by("bottom")[0], shoes: by("shoes")[0],
            accs: by("accessory").slice(0, 3), structure: full ? "B" : "A"};
  }
  function template(P) {
    var extra = P.full ? P.layers.length : Math.max(0, P.layers.length - 1);
    return P.full ? (extra ? "B2" : "B1") : (extra === 0 ? "A1" : extra === 1 ? "A2" : "A3");
  }
  function overlap(A, B) {
    var ix = Math.max(0, Math.min(A.x + A.w, B.x + B.w) - Math.max(A.x, B.x));
    var iy = Math.max(0, Math.min(A.y + A.h, B.y + B.h) - Math.max(A.y, B.y));
    return {ix: ix, iy: iy, area: ix * iy};
  }

  // ---- розкладка в одиницях; opts.k - фіксований масштаб (для «На місці» беремо масштаб повного образу) ----
  function layout(items, opts) {
    opts = opts || {};
    var P = parts(items), tpl = template(P), narrow = !!opts.narrow;
    var core = P.full || P.layers[0], extra = P.full ? P.layers : P.layers.slice(1);
    var u = {};
    [P.full].concat(P.layers, [P.bottom]).filter(Boolean).forEach(function (it) { u[it.id] = unitSize(it); });
    var low = P.full || P.bottom;
    if (P.shoes) {
      var su = unitSize(P.shoes), a = P.shoes.aspect || 1, need = (low ? u[low.id].w : 0) * SHOES_MIN_SHARE * (P.full ? 0.85 : 1);
      if (su.w < need) { su = {w: need, h: need / a}; var hmax = spec(P.shoes).h * 1.35; if (su.h > hmax) su = {w: hmax * a, h: hmax}; }
      u[P.shoes.id] = su;
    }
    if (!core && !P.bottom && !P.shoes) return {places: [], W: 600, H: H, k: 0, tpl: tpl, warnings: []};

    // 1) основна вертикаль (центр по x = 0)
    var rel = [], c = core ? u[core.id] : {w: 0, h: 0}, y = 0;
    if (core) { rel.push({it: core, x: -c.w / 2, y: 0, w: c.w, h: c.h, z: 12, kind: "main"}); y = P.full ? c.h + GAP : c.h * 0.88; }
    if (!P.full && P.bottom) { var b = u[P.bottom.id]; rel.push({it: P.bottom, x: -b.w / 2, y: y, w: b.w, h: b.h, z: 11, kind: "main"}); y += b.h + GAP; }
    if (P.shoes) { var sh = u[P.shoes.id]; rel.push({it: P.shoes, x: -sh.w / 2, y: y, w: sh.w, h: sh.h, z: 13, kind: "main"}); y += sh.h; }
    var stackH = y;
    // 2) додаткові шари праворуч від основи, у порядку вдягання зліва направо (основа → mid → outer).
    //    Основна вертикаль лишається ліворуч, шари - у верхній частині праворуч.
    var cxR = c.w / 2;
    if (extra[0]) {               // перший шар: заходить на основу на 20 % ширини вужчої з двох речей
      var m = u[extra[0].id];
      var mx = cxR - 0.2 * Math.min(m.w, c.w), my = P.full ? c.h * 0.03 : -m.h * 0.03;
      rel.push({it: extra[0], x: mx, y: my, w: m.w, h: m.h, z: 9, kind: "layer"});
      if (extra[1]) {             // зовнішній шар: праворуч, майже на рівні верху, заходить на 20 % власної ширини
        var o = u[extra[1].id];
        rel.push({it: extra[1], x: mx + m.w - o.w * 0.2, y: my + m.h * 0.03, w: o.w, h: o.h, z: 8, kind: "layer"});
      }
    }
    var maxY = Math.max.apply(null, rel.map(function (r) { return r.y + r.h; }));
    var minY = Math.min.apply(null, rel.map(function (r) { return r.y; }));
    var k = opts.k || Math.min((H - 2 * M) / (maxY - minY), K_MAX);
    rel.forEach(function (r) { r.x *= k; r.y = (r.y - minY) * k; r.w *= k; r.h *= k; });

    // 3) аксесуари.
    //    Порядок груп: від холоду (шапка, шарф, рукавички), дрібні прикраси, сумка й ремінь.
    //    Є додаткові шари (A2, A3, B2): аксесуари групою під шарами, праворуч від низу й взуття, а не на рівні
    //    шарів - композиція лишається компактним прямокутником без перевантаженої верхньої частини.
    //    Шарів немає (A1, B1): аксесуари з боків основної вертикалі - на 8 % і 56 % її висоти (один - праворуч
    //    унизу; два - ліворуч угорі й праворуч унизу; три - ліворуч і праворуч угорі, третій унизу праворуч або,
    //    якщо це не сумка чи ремінь, ліворуч).
    if (!narrow && P.accs.length) {
      var order = {cold: 0, small: 1, carry: 2};
      var accs = P.accs.map(function (it) { return {it: it, g: ACC[it.group] || ACC[""]}; })
        .sort(function (a1, a2) { return order[a1.g.grp] - order[a2.g.grp]; });
      var sizeOf = function (a1, cap) {
        var asp = a1.it.aspect || 1, big = Math.max(a1.g.min || ACC_MIN, Math.min(ACC_MAX, a1.g.s * k, cap || 1e9));
        return {w: asp >= 1 ? big : big * asp, h: asp >= 1 ? big / asp : big};
      };
      var coreR = rel[0], layersR = rel.filter(function (r) { return r.kind === "layer"; });
      var mainsR = rel.filter(function (r) { return r.kind === "main"; });
      if (layersR.length) {
        var lx0 = Math.min.apply(null, layersR.map(function (r) { return r.x; }));
        var lx1 = Math.max.apply(null, layersR.map(function (r) { return r.x + r.w; }));
        var ly1 = Math.max.apply(null, layersR.map(function (r) { return r.y + r.h; }));
        var lowRight = Math.max.apply(null, mainsR.filter(function (r) { return r !== coreR; }).map(function (r) { return r.x + r.w; }).concat([coreR.x + coreR.w]));
        var zx0 = Math.max(lx0, lowRight + ACC_GAP), zy0 = ly1 + ACC_GAP;
        var zy1 = Math.max.apply(null, mainsR.map(function (r) { return r.y + r.h; }));
        var zoneH = Math.max(ACC_MIN, zy1 - zy0), cap = Math.min(ACC_MAX, zoneH * 0.9);
        var sz = accs.map(function (a1) { return Object.assign({a: a1}, sizeOf(a1, cap)); });
        // «пелюстки» (правило трьох: не більше двох предметів на одній горизонталі):
        // 1 - один; 2 - по діагоналі; 3 - два вгорі, один нижче між ними
        var g2 = ACC_GAP, pos = [];
        if (sz.length === 1) pos = [{x: 0, y: 0}];
        else if (sz.length === 2) pos = [{x: 0, y: 0}, {x: sz[0].w + g2, y: sz[0].h * 0.45}];   // поруч, другий нижче
        else {
          var r1 = Math.max(sz[0].h, sz[1].h);
          pos = [{x: 0, y: (r1 - sz[0].h) / 2}, {x: sz[0].w + g2, y: (r1 - sz[1].h) / 2},
                 {x: Math.max(0, (sz[0].w + g2 + sz[1].w - sz[2].w) / 2), y: r1 + g2}];
        }
        var cw = Math.max.apply(null, sz.map(function (q, i) { return pos[i].x + q.w; }));
        var ch = Math.max.apply(null, sz.map(function (q, i) { return pos[i].y + q.h; }));
        var zoneRight = Math.max(lx1, zx0 + cw), zoneW = zoneRight - zx0;
        var fit = Math.min(1, (zy1 - zy0) / ch, zoneW / cw);           // група вміщується в зону
        var ox = zx0 + (zoneW - cw * fit) / 2, oy = zy0 + Math.max(0, (zy1 - zy0) - ch * fit) / 2;
        sz.forEach(function (q, i) {
          rel.push({it: q.a.it, x: ox + pos[i].x * fit, y: oy + pos[i].y * fit, w: q.w * fit, h: q.h * fit, z: 20, kind: "acc"});
        });
      } else {
        // симетрично навколо: місця угорі-ліворуч, угорі-праворуч, унизу-праворуч, унизу-ліворуч
        var bx0 = Math.min.apply(null, mainsR.map(function (r) { return r.x; }));
        var bx1 = Math.max.apply(null, mainsR.map(function (r) { return r.x + r.w; }));
        var by0 = Math.min.apply(null, mainsR.map(function (r) { return r.y; }));
        var by1 = Math.max.apply(null, mainsR.map(function (r) { return r.y + r.h; }));
        var upY = by0 + (by1 - by0) * 0.08, lowY = by0 + (by1 - by0) * 0.56;
        var slots = accs.length === 1 ? [["R", lowY]] : accs.length === 2 ? [["L", upY], ["R", lowY]]
          : [["L", upY], ["R", upY], ["R", lowY]];
        if (accs.length === 3 && accs[2].g.grp !== "carry") slots = [["L", upY], ["R", upY], ["L", lowY]];
        accs.forEach(function (a1, i) {
          var q = sizeOf(a1), side = slots[i][0], yA = slots[i][1];
          var edge = function (yTop) {      // край речей основної вертикалі на висоті аксесуара
            var band = mainsR.filter(function (r) { return r.y < yTop + q.h && r.y + r.h > yTop; });
            if (!band.length) band = mainsR;
            return side === "L" ? Math.min.apply(null, band.map(function (r) { return r.x; }))
                                : Math.max.apply(null, band.map(function (r) { return r.x + r.w; }));
          };
          var x = side === "L" ? edge(yA) - ACC_GAP - q.w : edge(yA) + ACC_GAP;
          rel.push({it: a1.it, x: x, y: yA, w: q.w, h: q.h, z: 20, kind: "acc"});
        });
      }
    }

    // 4) полотно за фактичним вмістом
    var bx0 = Math.min.apply(null, rel.map(function (r) { return r.x; })), bx1 = Math.max.apply(null, rel.map(function (r) { return r.x + r.w; }));
    var by1 = Math.max.apply(null, rel.map(function (r) { return r.y + r.h; }));
    var W = Math.max(bx1 - bx0 + 2 * M, H * 0.62), Hc = Math.max(H, by1 + 2 * M);
    var dx = (W - (bx1 - bx0)) / 2 - bx0, dy = M + (Hc - 2 * M - by1) / 2;
    var places = rel.map(function (r) { return Object.assign({}, r, {x: r.x + dx, y: r.y + dy}); });
    var body = places.filter(function (p) { return p.kind !== "acc"; });
    var glow = {x: Math.min.apply(null, body.map(function (p) { return p.x; })), y: Math.min.apply(null, body.map(function (p) { return p.y; }))};
    glow.w = Math.max.apply(null, body.map(function (p) { return p.x + p.w; })) - glow.x;
    glow.h = Math.max.apply(null, body.map(function (p) { return p.y + p.h; })) - glow.y;
    return {places: places, glow: glow, W: W, H: Hc, k: k, tpl: tpl, structure: P.structure, warnings: validate(places, W, Hc)};
  }

  // Не викликається в поточній розкладці.
  function petals(list, k) {
    var sz = list.map(function (a) {
      var asp = a.it.aspect || 1, big = Math.max(ACC_MIN, Math.min(ACC_MAX, a.g.s * k));
      return {it: a.it, w: asp >= 1 ? big : big * asp, h: asp >= 1 ? big / asp : big};
    });
    var g = 16, items = [];
    if (sz.length === 1) items.push(Object.assign({x: 0, y: 0}, sz[0]));
    else if (sz.length === 2) {
      items.push(Object.assign({x: 0, y: 0}, sz[0]));
      items.push(Object.assign({x: sz[0].w * 0.55, y: sz[0].h + g}, sz[1]));
    } else {
      items.push(Object.assign({x: 0, y: 0}, sz[0]));
      items.push(Object.assign({x: sz[0].w + g, y: sz[0].h * 0.35}, sz[1]));
      items.push(Object.assign({x: sz[0].w * 0.25, y: Math.max(sz[0].h, sz[0].h * 0.35 + sz[1].h) + g}, sz[2]));
    }
    var w = Math.max.apply(null, items.map(function (p) { return p.x + p.w; }));
    var h = Math.max.apply(null, items.map(function (p) { return p.y + p.h; }));
    return {items: items, w: w, h: h};
  }

  // Діагностика розкладки (warnings у результаті layout): вихід за поля полотна й надмірні перекриття.
  // На показ не впливає.
  function validate(places, W, H) {
    var warn = [];
    places.forEach(function (p) {
      if (p.x < M * 0.5 - 0.5 || p.y < M * 0.5 - 0.5 || p.x + p.w > W - M * 0.5 + 0.5 || p.y + p.h > H - M * 0.5 + 0.5) warn.push("за межами: " + p.it.name);
    });
    for (var a = 0; a < places.length; a++) for (var b = a + 1; b < places.length; b++) {
      var A = places[a], B = places[b];
      if (A.kind === "main" && B.kind === "main") continue;
      var o = overlap(A, B); if (o.area < 1) continue;
      if (A.kind === "acc" || B.kind === "acc") warn.push("аксесуар перекриває: " + A.it.name + " / " + B.it.name);
      else {   // шари: видимою має лишатися щонайменше 60 % площі кожної речі
        var frac = o.area / Math.min(A.w * A.h, B.w * B.h);
        if (frac > 0.4) warn.push("шари перекриваються на " + Math.round(frac * 100) + " %: " + A.it.name + " / " + B.it.name);
      }
    }
    return warn;
  }

  // ======================= показ =======================
  var dlg, state = null;

  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; }

  // Видимі межі фото без фону: зменшена копія (найбільша сторона - до 256 px), пікселі зі значенням альфа-каналу
  // понад 16 із 255. Для фото без вирізаного фону межі - усе зображення.
  function measure(it) {
    return new Promise(function (resolve) {
      var img = new Image();
      img.onload = function () {
        it.nw = img.naturalWidth; it.nh = img.naturalHeight; it.box = [0, 0, 1, 1];
        if (it.processed) {
          try {
            var s = Math.min(1, 256 / Math.max(it.nw, it.nh)), cw = Math.max(1, Math.round(it.nw * s)), ch = Math.max(1, Math.round(it.nh * s));
            var c = document.createElement("canvas"); c.width = cw; c.height = ch;
            var g = c.getContext("2d"); g.drawImage(img, 0, 0, cw, ch);
            var d = g.getImageData(0, 0, cw, ch).data, x0 = cw, y0 = ch, x1 = -1, y1 = -1;
            for (var y = 0; y < ch; y++) for (var x = 0; x < cw; x++) if (d[(y * cw + x) * 4 + 3] > 16) {
              if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y;
            }
            if (x1 >= x0) it.box = [x0 / cw, y0 / ch, (x1 + 1) / cw, (y1 + 1) / ch];
          } catch (e) { /* без обрізання */ }
        }
        it.aspect = ((it.box[2] - it.box[0]) * it.nw) / ((it.box[3] - it.box[1]) * it.nh) || 1;
        resolve(it);
      };
      img.onerror = function () { it.aspect = 1; it.box = [0, 0, 1, 1]; it.failed = true; resolve(it); };
      img.src = it.photo;
    });
  }

  function ensureDialog() {
    if (dlg) return dlg;
    dlg = el("dialog", "sl-board-dialog");
    dlg.setAttribute("aria-labelledby", "sl-board-title");
    dlg.innerHTML =
      '<div class="sl-board-head"><h2 class="h5 mb-0" id="sl-board-title"></h2>' +
      '<div class="sl-board-modes" role="group" aria-label="Режим показу" hidden>' +
      '<button type="button" data-mode="road">Для дороги</button><button type="button" data-mode="site">На місці</button></div>' +
      '<button type="button" class="btn-close" data-board-close aria-label="Закрити"></button></div>' +
      '<ol class="sl-board-strip" aria-label="Послідовність шарів"></ol>' +
      '<div class="sl-board-body"><div class="sl-board-canvas"></div></div><div class="sl-board-accrow"></div>' +
      '<p class="sl-board-note small text-muted mb-0"></p>';
    document.body.appendChild(dlg);
    dlg.addEventListener("click", function (e) {
      if (e.target === dlg || e.target.closest("[data-board-close]")) { dlg.close(); return; }
      var m = e.target.closest("[data-mode]");
      if (m && state) { state.mode = m.dataset.mode; render(); return; }
    });
    window.addEventListener("resize", function () { if (dlg.open && state) render(); });
    return dlg;
  }

  function visibleItems() {
    return state.items.filter(function (i) { return !(state.mode === "site" && i.removable); });
  }

  function render() {
    var canvas = dlg.querySelector(".sl-board-canvas"), accRow = dlg.querySelector(".sl-board-accrow");
    var box = dlg.querySelector(".sl-board-body").clientWidth || canvas.parentNode.clientWidth;
    var narrow = box > 0 && box < 640;
    // Полотно й масштаб - за повним образом («Для дороги»). «На місці» перекомпоновує видимі речі за своїм
    // шаблоном у тому самому масштабі й центрує результат на тому самому полотні.
    var full = layout(state.items, {narrow: narrow}), shown = visibleItems();
    var visible = {}; shown.forEach(function (i) { visible[i.id] = true; });
    var L = full;
    if (state.mode === "site" && shown.length !== state.items.length) {
      var part = layout(shown, {narrow: narrow, k: full.k}), sx = (full.W - part.W) / 2, sy = (full.H - part.H) / 2;
      part.places.forEach(function (p) { p.x += sx; p.y += sy; });
      if (part.glow) { part.glow.x += sx; part.glow.y += sy; }
      L = {places: part.places, glow: part.glow, W: full.W, H: full.H, k: full.k};
    }
    canvas.style.setProperty("--sl-board-ratio", L.W + " / " + L.H);
    canvas.style.setProperty("--sl-board-r", String(L.W / L.H));
    var px = 100 / L.W, py = 100 / L.H, items = shown;
    var nodes = canvas._nodes || (canvas._nodes = {}), keep = {};
    L.places.forEach(function (p) {
      var it = p.it, n = nodes[it.id];
      keep[it.id] = true;
      if (!n) {
        n = el("div", "sl-board-item" + (it.processed ? "" : " is-original"));
        var img = el("img"); img.src = it.photo; img.alt = it.role_label + ": " + it.name; img.draggable = false;
        var bw = it.box[2] - it.box[0], bh = it.box[3] - it.box[1];
        img.style.width = (100 / bw) + "%"; img.style.height = (100 / bh) + "%";
        img.style.left = (-it.box[0] / bw * 100) + "%"; img.style.top = (-it.box[1] / bh * 100) + "%";
        n.appendChild(img); n.title = it.role_label + ": " + it.name;
        n.style.opacity = "0"; canvas.appendChild(n); nodes[it.id] = n;
        void n.offsetWidth;
      }
      n.classList.toggle("is-acc", p.kind === "acc");
      var s = n.style;
      s.left = (p.x * px) + "%"; s.top = (p.y * py) + "%"; s.width = (p.w * px) + "%"; s.height = (p.h * py) + "%";
      s.zIndex = p.z; s.opacity = visible[it.id] ? "1" : "0";
    });
    Object.keys(nodes).forEach(function (id) {
      var on = keep[id] && visible[id];
      nodes[id].style.pointerEvents = on ? "" : "none";
      if (!keep[id]) nodes[id].style.opacity = "0";
    });
    // м'яка світла зона позаду образу (ширша за речі, без контуру)
    var glow = canvas.querySelector(".sl-board-glow") || canvas.insertBefore(el("div", "sl-board-glow"), canvas.firstChild);
    if (L.glow) {
      var gx = L.glow.w * 0.22, gy = L.glow.h * 0.08;
      glow.style.left = ((L.glow.x - gx) * px) + "%"; glow.style.top = ((L.glow.y - gy) * py) + "%";
      glow.style.width = ((L.glow.w + 2 * gx) * px) + "%"; glow.style.height = ((L.glow.h + 2 * gy) * py) + "%";
    }
    // вузький екран (ширина області менше 640 px): аксесуари рядком під дошкою
    accRow.innerHTML = "";
    if (narrow) items.filter(function (i) { return i.role === "accessory"; }).forEach(function (a) {
      var c = el("figure", "sl-board-accchip"), img = el("img"); img.src = a.photo; img.alt = a.name;
      c.appendChild(img); c.appendChild(el("figcaption", "", a.name)); accRow.appendChild(c);
    });
    // рядок послідовності шарів
    var P = parts(items), seq = (P.full ? [P.full] : []).concat(P.layers), strip = dlg.querySelector(".sl-board-strip");
    strip.innerHTML = "";
    strip.hidden = seq.length < 2;
    seq.forEach(function (it, i) {
      var li = el("li"), b = el("span", "sl-board-chip");
      var img = el("img"); img.src = it.photo; img.alt = "";
      b.appendChild(img); b.appendChild(el("span", "", it.name + (it.removable && state.venue === "indoor_commute" ? " · для дороги" : "")));
      li.appendChild(b); strip.appendChild(li);
      if (i < seq.length - 1) strip.appendChild(el("li", "sl-board-arrow", "→"));
    });
    dlg.querySelectorAll("[data-mode]").forEach(function (b) { b.setAttribute("aria-pressed", String(b.dataset.mode === state.mode)); });
    var originals = items.filter(function (i) { return !i.processed; });
    var note = dlg.querySelector(".sl-board-note");
    note.textContent = originals.length ? "Без вирізаного фону показано: " + originals.map(function (i) { return i.name; }).join(", ") +
      ". Щоб образ виглядав акуратніше, відкрийте річ і скористайтеся «Видалити фон»." : "";
  }

  function open(rank) {
    var src = document.getElementById("sl-board-data-" + rank);
    if (!src) return;
    var data = JSON.parse(src.textContent);
    ensureDialog();
    var canvas = dlg.querySelector(".sl-board-canvas");
    canvas.innerHTML = ""; canvas._nodes = {};
    dlg.querySelector("#sl-board-title").textContent = "Образ " + data.rank;
    var hasRemovable = data.items.some(function (i) { return i.removable; });
    var modes = dlg.querySelector(".sl-board-modes");
    modes.hidden = !(data.venue === "indoor_commute" && hasRemovable);
    state = {items: data.items, venue: data.venue, mode: "road"};
    if (typeof dlg.showModal === "function") dlg.showModal(); else dlg.setAttribute("open", "");
    canvas.classList.add("is-loading");
    Promise.all(state.items.map(measure)).then(function () { canvas.classList.remove("is-loading"); render(); });
  }

  document.addEventListener("click", function (e) {
    var b = e.target.closest("[data-board-open]");
    if (b) { e.preventDefault(); open(b.dataset.boardOpen); }
  });

  window.SLBoard = {layout: layout, unitSize: unitSize, open: open};
})();
