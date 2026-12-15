// NYSaves "Copy 529 as CSV" bookmarklet (#83, #128).
// Copies the open account's holdings as a NYSaves CSV to upload on the
// Accounts page. Needs no token. Rebuild after editing:
//   python manage.py build_bookmarklets
(function () {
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
  var rows = [["Account Number", "Account Name", "Portfolio Name", "Units", "Unit Price", "Current Value"]];
  if (data && data.params && Array.isArray(data.params.list)) {
    data.params.list.forEach(function (x) {
      var t = tx(dec((x.item.toggleTitle || "").replace(/<[^>]+>/g, "")));
      var v = {};
      (x.item.values || []).forEach(function (o) {
        v[(o.type || "").trim()] = (o.definition && o.definition[0]) || "";
      });
      var u = num(v["Units"]);
      if (t && u) rows.push([acct, name, t, u, num(v["Price"]), num(v["Current Value"])]);
    });
  }
  if (rows.length < 2) { alert("No NYSaves holdings found on this page."); return; }
  if (!acct) {
    alert("No account number found on the page. Open an account's holdings view and try again.");
    return;
  }
  var csv = rows.map(function (r) {
    return r.map(function (c) { return /[",\n]/.test(c) ? '"' + c.replace(/"/g, '""') + '"' : c; }).join(",");
  }).join("\n");
  function done(n) {
    alert("Copied " + n + " holdings as CSV. Paste into a .csv file and upload it on the Accounts page (NY 529).");
  }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(csv).then(function () { done(rows.length - 1); },
                                            function () { window.prompt("Copy this CSV:", csv); });
  } else {
    window.prompt("Copy this CSV:", csv);
  }
})();
