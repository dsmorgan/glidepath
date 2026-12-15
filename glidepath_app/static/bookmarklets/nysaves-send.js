// NYSaves "Send 529 -> Glidepath" bookmarklet (#83, #104, #128).
// Reads the open account's holdings from the NYSaves page and posts them to
// Glidepath's /import/nysaves/submit/. The import page fills in the token
// (T) and the submit URL (U). Rebuild after editing:
//   python manage.py build_bookmarklets
(function () {
  var T="__GLIDEPATH_TOKEN__", U="__GLIDEPATH_SUBMIT_URL__";
  function tx(s) { return (s || "").replace(/\s+/g, " ").trim(); }
  function dec(s) {
    return (s || "").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"')
      .replace(/&#39;/g, "'").replace(/&amp;/g, "&");
  }
  function num(s) { return (s || "").replace(/[$,]/g, "").trim(); }
  var an = document.querySelector(".unite-header-account-number");
  // Drop format and control characters (zero-width space, BOM, ...), which
  // \s misses, so a number made only of them counts as blank (#188).
  var acct = an ? tx(an.textContent.replace(/\p{Cf}/gu, "").replace(/\p{Cc}/gu, " ")) : "";
  var opt = document.querySelector("#jumpAcct option:checked") ||
    document.querySelector("#jumpAcct option[selected]");
  var name = opt ? tx(opt.textContent).replace(/^\d+\s*-\s*/, "") : "";
  // The holdings are JSON in a Knockout component comment.
  var data = null, it = document.createNodeIterator(document.body, NodeFilter.SHOW_COMMENT), c;
  while ((c = it.nextNode())) {
    var m = c.nodeValue.match(/ko component:\s*(\{"name".*\}\})\s*$/);
    if (m) {
      try {
        var d = JSON.parse(m[1]);
        if (d.name == "UniteAccordion") { data = d; break; }
      } catch (e) {}
    }
  }
  var pos = [];
  if (data && data.params && Array.isArray(data.params.list)) {
    data.params.list.forEach(function (x) {
      var t = tx(dec((x.item.toggleTitle || "").replace(/<[^>]+>/g, "")));
      var v = {};
      (x.item.values || []).forEach(function (o) {
        v[(o.type || "").trim()] = (o.definition && o.definition[0]) || "";
      });
      var u = num(v["Units"]);
      if (t && u) {
        pos.push({portfolio_name: t, units: u, unit_price: num(v["Price"]),
                  current_value: num(v["Current Value"])});
      }
    });
  }
  if (!pos.length) {
    alert("No NYSaves holdings found. Open an account's holdings/summary view and try again.");
    return;
  }
  if (!acct) {
    alert("No account number found on the page. Open an account's holdings view and try again.");
    return;
  }
  fetch(U, {method: "POST", headers: {"Content-Type": "text/plain"},
            body: JSON.stringify({token: T, account_number: acct, account_name: name, positions: pos})})
    .then(function (r) { return r.json(); })
    .then(function (j) {
      if (!j.ok) { alert("Import failed: " + (j.error || "unknown error")); return; }
      alert("Imported account " + acct + ": matched " + j.matched + ", unmatched " + (j.unmatched || []).length +
        ((j.errors || []).length ? "\n\nErrors:\n" + j.errors.join("\n") : "") +
        ((j.warnings || []).length ? "\n\nWarnings:\n" + j.warnings.join("\n") : "") +
        (j.replaced_note ? "\n\n" + j.replaced_note : ""));
    })
    .catch(function (e) {
      alert("Could not reach Glidepath at " + U + ". If it's on http://localhost, use the Copy-as-CSV bookmarklet instead.\n\n" + e);
    });
})();
