/* Vindex site: header, lazy videos, product animation, tabs and the application form. */
(function () {
  var still = matchMedia("(prefers-reduced-motion: reduce)").matches;
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };

  // header turns solid once you scroll
  var h = $("header");
  if (h && !h.classList.contains("solid")) {
    var u = function () { h.classList.toggle("scrolled", scrollY > 40); };
    u(); addEventListener("scroll", u, { passive: true });
  }

  // background videos: still for reduced motion, lower ones only load when near
  if (still) $$("video").forEach(function (v) { v.removeAttribute("autoplay"); v.pause(); });
  var start = function (v) {
    $$("source[data-src]", v).forEach(function (x) { x.src = x.dataset.src; });
    v.load(); if (!still) v.play().catch(function () {});
  };
  var lazy = $$("video.lazy");
  if (!("IntersectionObserver" in window)) lazy.forEach(start);
  else {
    var io = new IntersectionObserver(function (es) {
      es.forEach(function (e) { if (e.isIntersecting) { io.unobserve(e.target); start(e.target); } });
    }, { rootMargin: "400px" });
    lazy.forEach(function (v) { io.observe(v); });
  }

  // product page: the case being built
  var viz = $("#viz");
  if (viz) {
    var parts = $$("[data-at]", viz), step = 0, timer = null, LAST = 9;
    var show = function (n) {
      step = n; viz.dataset.step = n;
      parts.forEach(function (p) { p.classList.toggle("on", n >= +p.dataset.at); });
    };
    var tick = function () {
      show(step >= LAST ? 0 : step + 1);
      timer = setTimeout(tick, step === LAST ? 3200 : step === 0 ? 700 : step === 7 ? 1600 : 850);
    };
    if (still) show(7);
    else if ("IntersectionObserver" in window) {
      new IntersectionObserver(function (es) {
        if (es[0].isIntersecting) { if (!timer) tick(); }
        else { clearTimeout(timer); timer = null; }
      }).observe(viz);
    } else tick();
  }

  // product page: dispute type tabs
  var tabs = $$(".tabs [role=tab]"), panels = $$(".tpanel");
  tabs.forEach(function (t, i) {
    t.addEventListener("click", function () {
      tabs.forEach(function (x, j) { x.setAttribute("aria-selected", i === j); });
      panels.forEach(function (p, j) { p.hidden = i !== j; });
    });
  });

  // application form: three stages, then send
  var f = $("#apply");
  if (!f) return;
  var stages = $$(".stage", f), at = 0, err = $("#err");
  var back = $("#back"), next = $("#next"), send = $("#send"), steps = $$(".progress span", f), bar = $(".bar i", f);
  var go = function (n) {
    at = n; err.textContent = "";
    stages.forEach(function (s, i) { s.hidden = i !== n; });
    steps.forEach(function (s, i) { s.classList.toggle("on", i <= n); });
    bar.style.width = ((n + 1) / stages.length * 100) + "%";
    back.hidden = n === 0; next.hidden = n === stages.length - 1; send.hidden = !next.hidden;
    var first = $("input:not(.hp),select", stages[n]); if (first && n) first.focus();
  };
  var ok = function () {
    var bad = $$("input,select,textarea", stages[at]).filter(function (x) { return !x.checkValidity(); })[0];
    if (!bad) return true;
    err.textContent = bad.type === "email" && bad.value ? "Please check your email address." :
      bad.name === "agree" ? "Please tick the box so we can reply to you." : "Please answer every question to continue.";
    bad.focus(); return false;
  };
  next.addEventListener("click", function () { if (ok()) go(at + 1); });
  back.addEventListener("click", function () { go(at - 1); });
  go(0);

  var A = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
  var ref = function () { var s = "VX-"; for (var i = 0; i < 6; i++) s += A[Math.floor(Math.random() * A.length)]; return s; };
  var replyBy = function () {
    var d = new Date(), n = 0;
    while (n < 2) { d.setDate(d.getDate() + 1); if (d.getDay() % 6) n++; }
    return d.toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long" });
  };
  var labels = { first: "First name", last: "Last name", email: "Email", role: "Role", business: "Business", website: "Website",
    sells: "Sells", stripe: "Takes payments through Stripe", volume: "Monthly card sales", disputes: "Disputes a month",
    amount: "Usual amount disputed", today: "Handles disputes today by", notes: "Notes" };
  var done = function (r) {
    f.hidden = true; $("#ref").textContent = r; $("#by").textContent = "By " + replyBy();
    var d = $("#done"); d.hidden = false; d.focus(); scrollTo({ top: 0, behavior: still ? "auto" : "smooth" });
  };
  f.addEventListener("submit", function (e) {
    e.preventDefault();
    if (at !== stages.length - 1) { if (ok()) go(at + 1); return; }
    if (f.botcheck.checked || !ok()) return;
    var r = ref(), data = {}, lines = [];
    Object.keys(labels).forEach(function (k) {
      var v = (f[k].value || "").trim(); data[labels[k]] = v; if (v) lines.push(labels[k] + ": " + v);
    });
    var key = f.dataset.key;
    if (!key) {  // no form service set up yet: hand over to the visitor's email app
      location.href = "mailto:" + f.dataset.to + "?subject=" + encodeURIComponent("Application " + r + ": " + data.Business) +
        "&body=" + encodeURIComponent(lines.join("\n") + "\nReference: " + r);
      done(r); return;
    }
    send.disabled = true; send.textContent = "Sending…";
    data.access_key = key; data.subject = "Application " + r + ": " + data.Business; data.from_name = "Vindex website";
    data.replyto = data.Email; data.Reference = r; data.botcheck = false;
    fetch("https://api.web3forms.com/submit", { method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" }, body: JSON.stringify(data) })
      .then(function (x) { return x.json(); })
      .then(function (j) { if (!j.success) throw 0; done(r); })
      .catch(function () {
        send.disabled = false; send.textContent = "Submit application";
        err.innerHTML = 'That didn\'t send. Please try again, or email <a href="mailto:' + f.dataset.to + '">' + f.dataset.to + "</a>.";
      });
  });
})();
