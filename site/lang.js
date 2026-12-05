// Language switch (EN / FR). Content in both languages is in the page, marked lang="en"
// or lang="fr"; CSS shows only the blocks of <html data-lang>. The choice is kept in
// localStorage (nothing is sent anywhere).
// The published pages are built by build.py with one language each (/ and /fr/); they
// carry <html data-static-lang> and need none of this.
(function () {
  const KEY = "dio-lang";
  const root = document.documentElement;
  if (root.hasAttribute("data-static-lang")) return;

  function initial() {
    try {
      const saved = localStorage.getItem(KEY);
      if (saved === "en" || saved === "fr") return saved;
    } catch (e) { /* storage blocked: use the browser language */ }
    return (navigator.language || "en").toLowerCase().startsWith("fr") ? "fr" : "en";
  }

  function apply(lang) {
    root.dataset.lang = lang;
    root.lang = lang;
    document.querySelectorAll(".lang-switch button").forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.lang === lang)));
    const title = document.querySelector(`meta[name="title-${lang}"]`);
    if (title) document.title = title.content;
  }

  apply(initial());
  document.addEventListener("DOMContentLoaded", () => {
    apply(root.dataset.lang);
    document.querySelectorAll(".lang-switch button").forEach((b) =>
      b.addEventListener("click", () => {
        apply(b.dataset.lang);
        try { localStorage.setItem(KEY, b.dataset.lang); } catch (e) { /* ignore */ }
      }));
  });
})();

// Contact email, kept out of the HTML against spam harvesters: the address is stored
// reversed in data-u / data-d and the mailto: link is only built when the link is used.
document.addEventListener("DOMContentLoaded", () => {
  const reverse = (s) => s.split("").reverse().join("");
  document.querySelectorAll("a.email").forEach((a) => {
    const build = () => {
      const subject = a.dataset.subject ? "?subject=" + encodeURIComponent(a.dataset.subject) : "";
      a.href = "mailto:" + reverse(a.dataset.u) + "@" + reverse(a.dataset.d) + subject;
    };
    ["mousedown", "focus", "touchstart"].forEach((type) => a.addEventListener(type, build, { passive: true }));
  });
});
