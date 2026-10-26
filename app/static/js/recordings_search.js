// Filters the recordings table on the client only; the server has already sent just the
// recordings this user may see, so nothing new is fetched or revealed by typing here.
(function () {
  var input = document.getElementById("recording-search");
  if (!input) return;
  function apply() {
    var q = input.value.trim().toLowerCase();
    document.querySelectorAll("#recordings-list tbody tr").forEach(function (row) {
      row.classList.toggle("d-none", q !== "" && !row.textContent.toLowerCase().includes(q));
    });
  }
  input.addEventListener("input", apply);

  // Words said in a meeting: searched on the server, in the transcripts this user may see.
  var box = document.getElementById("transcript-results");
  var list = document.getElementById("transcript-results-list");
  var timer = null;
  var latest = 0;
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    return node;
  }
  function show(results) {
    list.replaceChildren();
    results.forEach(function (r) {
      var li = el("li", "transcript-hit");
      var link = el("a", null, r.title);
      link.href = "/recordings/" + r.id;
      var snippet = el("div", "transcript-hit-snippet");
      snippet.lang = "bn";
      snippet.append(document.createTextNode(r.before), el("mark", null, r.match), document.createTextNode(r.after));
      li.append(link, el("span", "text-secondary small ms-2", r.date), snippet);
      list.append(li);
    });
    box.classList.toggle("d-none", results.length === 0);
  }
  function searchTranscripts() {
    var q = input.value.trim();
    var ticket = ++latest;
    if (q.length < 2) return show([]);
    fetch("/recordings/transcript-search?q=" + encodeURIComponent(q), {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    })
      .then(function (res) { return res.ok ? res.json() : { results: [] }; })
      .then(function (data) { if (ticket === latest) show(data.results || []); })
      .catch(function () {});
  }
  if (box && list) {
    input.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(searchTranscripts, 350);
    });
  }
  document.body.addEventListener("htmx:afterSwap", function (e) {
    if (e.target && e.target.id === "recordings-list") apply();
  });
})();
