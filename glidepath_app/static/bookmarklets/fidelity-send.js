// Fidelity "Send Fidelity -> Glidepath" bookmarklet (#128).
//
// UNVERIFIED: written without access to Fidelity's signed-in positions
// page, so it assumes as little as it can about that page. It looks for any
// table or ARIA grid with Symbol, Quantity and Current Value column headers,
// reads accounts from the rows that name an account number, and asks before
// it sends anything. When it can't read the page it says what it was
// looking for, sends nothing, and offers to copy a page outline (column
// names and the shape of the first rows, with every letter and digit
// replaced) so the selectors can be fixed.
//
// Posts {token, accounts: [{account_number, account_name, positions}]} to
// /import/fidelity/submit/, using the column names of Fidelity's positions
// CSV: first with "preview": true (nothing stored; Glidepath checks the
// accounts and names any of the latest Fidelity export left out), then,
// after you confirm, for real. The import page fills in the token (T) and the submit URL (U).
// Rebuild after editing:
//   python manage.py build_bookmarklets
(function () {
  var T="__GLIDEPATH_TOKEN__", U="__GLIDEPATH_SUBMIT_URL__";
  var GRID = "table, [role=grid], [role=treegrid], [role=table]";
  var ROW = "tr, [role=row]";
  var CELL = "th, td, [role=columnheader], [role=rowheader], [role=gridcell], [role=cell]";
  // Header text -> field, matching Fidelity's positions CSV columns.
  var COLUMNS = [
    ["symbol", /^symbol\b/i],
    ["description", /^(description|name)\b/i],
    ["quantity", /^(quantity|shares)\b/i],
    ["last_price", /^last price(?! change)/i],
    ["last_price_change", /^last price change/i],
    ["current_value", /^current value/i],
    ["cost_basis_total", /^(cost basis total|total cost basis|cost basis)$/i],
    ["average_cost_basis", /^(average cost basis|avg cost basis|average cost)\b/i]
  ];
  // A guess at an account number: "X12345678", "123-456789" or "12345678".
  var ACCOUNT = /\b([A-Z]?\d{2,3}-?\d{5,6})\b/;

  // Text with format characters (zero-width space, bidi overrides, BOM)
  // removed and control characters and whitespace collapsed to one space.
  function tx(s) { return (s || "").replace(/\p{Cf}/gu, "").replace(/[\s\p{Cc}]+/gu, " ").trim(); }
  function all(root, sel) { return Array.prototype.slice.call(root.querySelectorAll(sel)); }
  // The first number in a cell, without "$", "," or a leading "+".
  function num(s) {
    var m = tx(s).match(/[-+]?\$?\d[\d,]*(?:\.\d+)?|[-+]?\$?\.\d+/);
    return m ? m[0].replace(/[$,+]/g, "") : "";
  }
  function shape(s) { return tx(s).slice(0, 60).replace(/[A-Za-z]/g, "a").replace(/\d/g, "9"); }

  // Cells of one logical row, indexed by aria-colindex when the grid uses it
  // (a grid with pinned columns renders one row as several elements).
  function cellsOf(rowEls) {
    var cells = [];
    rowEls.forEach(function (r) {
      all(r, CELL).forEach(function (c) {
        var ci = parseInt(c.getAttribute("aria-colindex"), 10);
        if (ci > 0) cells[ci - 1] = c; else cells.push(c);
      });
    });
    return cells;
  }
  // Logical rows in display order: grouped and sorted by aria-rowindex when
  // every row has one, else in document order.
  function rowsOf(grid) {
    var els = all(grid, ROW);
    var indexed = els.every(function (r) { return parseInt(r.getAttribute("aria-rowindex"), 10) > 0; });
    if (!indexed) return els.map(function (r) { return [r]; });
    var groups = {}, keys = [];
    els.forEach(function (r) {
      var k = parseInt(r.getAttribute("aria-rowindex"), 10);
      if (!groups[k]) { groups[k] = []; keys.push(k); }
      groups[k].push(r);
    });
    keys.sort(function (a, b) { return a - b; });
    return keys.map(function (k) { return groups[k]; });
  }
  function headerMap(cells) {
    var map = {};
    cells.forEach(function (cell, i) {
      var t = tx(cell && cell.textContent);
      COLUMNS.forEach(function (c) {
        if (map[c[0]] === undefined && c[1].test(t)) map[c[0]] = i;
      });
    });
    var ok = map.symbol !== undefined && map.quantity !== undefined && map.current_value !== undefined;
    return ok ? map : null;
  }

  var accounts = [], byNumber = {}, current = null, orphans = 0, tableFound = false;
  var seen = new Set();
  all(document, GRID).forEach(function (grid) {
    var map = null;
    rowsOf(grid).forEach(function (rowEls) {
      if (rowEls.some(function (r) { return seen.has(r); })) return;
      rowEls.forEach(function (r) { seen.add(r); });
      var cells = cellsOf(rowEls);
      if (!map) {
        map = headerMap(cells);
        if (map) tableFound = true;
        return;
      }
      var symbolCell = cells[map.symbol];
      var symbolText = symbolCell ? tx(symbolCell.textContent) : "";
      var symbol = symbolText.split(" ")[0];
      if (!symbol || cells.filter(Boolean).length < 3 || ACCOUNT.test(symbolText)) {
        // A row naming an account (a short row, or one with the account in
        // the Symbol column) starts that account's positions.
        var text = ACCOUNT.test(symbolText) ? symbolText
          : tx(rowEls.map(function (r) { return r.textContent; }).join(" "));
        var m = text.match(ACCOUNT);
        if (m) {
          var number = m[1];
          var label = text.replace(m[0], "").replace(/[-+]?\$[\d,.]+|[-+]?[\d,.]+%/g, "");
          if (!byNumber[number]) {
            byNumber[number] = {account_number: number,
                                account_name: tx(label.replace(/[()|]/g, " ")).slice(0, 100),
                                positions: []};
            accounts.push(byNumber[number]);
          }
          current = byNumber[number];
        }
        return;
      }
      if (/^(total|account total|grand total)\b/i.test(symbolText)) return;
      if (!current) { orphans++; return; }
      var p = {};
      COLUMNS.forEach(function (c) {
        var cell = cells[map[c[0]]];
        if (map[c[0]] === undefined || !cell) return;
        p[c[0]] = c[0] === "symbol" ? symbol : c[0] === "description" ? tx(cell.textContent) : num(cell.textContent);
      });
      current.positions.push(p);
    });
  });

  function columnHeader(grid, h) {
    if (h.getAttribute("role") === "columnheader") return true;
    return all(grid, "thead").some(function (head) { return all(head, "th").indexOf(h) >= 0; });
  }
  function outline() {
    var out = {path: location.pathname.replace(/\d/g, "9"), grids: [], customTags: {}};
    all(document, GRID).slice(0, 8).forEach(function (g) {
      var rows = all(g, ROW);
      out.grids.push({
        tag: g.tagName, role: g.getAttribute("role"),
        cls: (g.getAttribute("class") || "").replace(/\d/g, "9").slice(0, 120),
        rows: rows.length,
        // Column headers keep their words; any other th (a row header in
        // the body can hold a name) is shaped like a cell.
        headers: all(g, "th, [role=columnheader]").slice(0, 30).map(function (h) {
          return columnHeader(g, h) ? tx(h.textContent).slice(0, 40).replace(/\d/g, "9") : shape(h.textContent);
        }),
        sample: rows.slice(0, 8).map(function (r) {
          return {rowindex: r.getAttribute("aria-rowindex"),
                  cls: (r.getAttribute("class") || "").replace(/\d/g, "9").slice(0, 120),
                  cells: all(r, CELL).slice(0, 14).map(function (c) {
                    return [c.getAttribute("aria-colindex"), shape(c.textContent)];
                  })};
        })
      });
    });
    all(document, "*").forEach(function (el) {
      var t = el.tagName.toLowerCase();
      if (t.indexOf("-") > 0 && Object.keys(out.customTags).length < 60) {
        out.customTags[t] = (out.customTags[t] || 0) + 1;
      }
    });
    return JSON.stringify(out, null, 1);
  }
  function fail(message) {
    var copy = confirm("Glidepath: " + message + " Nothing was sent.\n\n" +
      "Copy a page outline to fix this bookmarklet? It lists the tables' column names and the " +
      "shape of their first rows, with every letter replaced by a and every digit by 9, so it " +
      "holds no names or numbers. Read it before you share it.");
    if (!copy) return;
    var text = outline();
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { alert("Outline copied."); },
                                               function () { window.prompt("Copy this outline:", text); });
    } else {
      window.prompt("Copy this outline:", text);
    }
  }

  if (!tableFound) {
    fail("No positions table found: no table or grid on this page has Symbol, Quantity and " +
         "Current Value column headers. Open Positions for all accounts and try again.");
    return;
  }
  if (orphans) {
    fail("Found " + orphans + " position rows before any row naming an account number, so it " +
         "can't tell which account they belong to.");
    return;
  }
  var total = accounts.reduce(function (n, a) { return n + a.positions.length; }, 0);
  var empty = accounts.filter(function (a) { return !a.positions.length; });
  if (!total || empty.length) {
    fail("Found the positions table, but " + (total ? empty.length + " of " + accounts.length +
         " accounts have" : "no account has") + " positions under it.");
    return;
  }
  var summary = accounts.map(function (a) {
    return "  ..." + a.account_number.slice(-4) + (a.account_name ? " " + a.account_name : "") +
      ": " + a.positions.length + " positions";
  }).join("\n");
  function send(body) {
    return fetch(U, {method: "POST", headers: {"Content-Type": "text/plain"}, body: JSON.stringify(body)})
      .then(function (r) { return r.json(); });
  }
  // A preview stores nothing: Glidepath checks the accounts and says which
  // accounts of the latest Fidelity export this leaves out.
  send({token: T, accounts: accounts, preview: true})
    .then(function (p) {
      if (!p.ok) { alert("Glidepath refused the import: " + (p.error || "unknown error")); return; }
      if (!confirm("Found " + accounts.length + " Fidelity accounts and " + total + " positions:\n" +
                   summary + (p.omitted_note ? "\n\n" + p.omitted_note : "") +
                   "\n\nCheck that this is every account and every position on the page " +
                   "(scroll to load them all first), then choose OK to send them to Glidepath.")) {
        return;
      }
      return send({token: T, accounts: accounts}).then(function (j) {
        if (!j.ok) { alert("Import failed: " + (j.error || "unknown error")); return; }
        alert("Imported " + j.accounts + " accounts, " + j.matched + " positions." +
          ((j.warnings || []).length ? "\n\nWarnings:\n" + j.warnings.join("\n") : "") +
          (j.replaced_note ? "\n\n" + j.replaced_note : "") +
          (j.omitted_note ? "\n\n" + j.omitted_note : ""));
      });
    })
    .catch(function (e) {
      alert("Could not reach Glidepath at " + U + ". Download Fidelity's positions CSV and upload " +
            "it on the Accounts page instead.\n\n" + e);
    });
})();
