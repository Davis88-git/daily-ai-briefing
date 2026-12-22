(function () {
  "use strict";

  function all(node, selector) {
    return Array.prototype.slice.call(node.querySelectorAll(selector));
  }
  function escape(text) {
    return text.replace(/[\s\u00a0]+/g, " ").trim().replace(/[\\`*_[\]<>#~]/g, "\\$&");
  }
  function text(node, selector) {
    var match = node.querySelector(selector);
    return match ? escape(match.textContent) : "";
  }
  function link(anchor) {
    if (!anchor) return "";
    var label = escape(anchor.textContent);
    var url = anchor.href;
    if (!/^https?:\/\//i.test(url)) return label;
    return "[" + label + "](" + url.replace(/[()<>\\]/g, function (char) {
      return "%" + char.charCodeAt(0).toString(16).toUpperCase();
    }) + ")";
  }
  function line(node, anchor, summary, indent) {
    var source = text(node, "[data-md-source]");
    var details = text(node, summary);
    return indent + "- **" + link(node.querySelector(anchor)) + "**" +
      (source ? " *(" + source + ")*" : "") + (details ? " — " + details : "");
  }

  function briefing(top) {
    var cards = all(document, "main .category .card");
    var selected = top ? cards.filter(function (card) {
      return card.hasAttribute("data-md-top") || card.querySelector(".badge");
    }) : cards;
    if (top && !selected.length) selected = cards.slice(0, 5);
    var heading = text(document, ".masthead h1");
    var date = text(document, ".masthead .kicker");
    var sections = ["# " + heading + " · " + date];
    all(document, "main .category").forEach(function (group) {
      var items = all(group, ".card").filter(function (card) { return selected.indexOf(card) !== -1; });
      if (!items.length) return;
      var lines = [];
      items.forEach(function (card) {
        lines.push(line(card, "h3 a", ".summary", ""));
        all(card, ".cluster li").forEach(function (cluster) {
          lines.push(line(cluster, "a", ".cluster-summary", "  "));
        });
        all(card, ".points li").forEach(function (point) {
          lines.push("  - " + escape(point.textContent));
        });
      });
      sections.push("## " + text(group, "h2") + "\n\n" + lines.join("\n"));
    });
    return sections.join("\n\n") + "\n";
  }

  function weekly() {
    var subtitle = text(document, ".masthead .meta");
    var sections = ["# " + text(document, ".masthead h1") + (subtitle ? " (" + subtitle + ")" : "")];
    var intro = text(document, "[data-md-intro]");
    if (intro) sections.push(intro);
    all(document, "[data-md-section]").forEach(function (section) {
      sections.push("## " + text(section, "h2"));
      var cards = all(section, ".card");
      if (!cards.length) {
        var takeaways = all(section, "li").map(function (item) { return "- " + escape(item.textContent); });
        if (takeaways.length) sections.push(takeaways.join("\n"));
      }
      cards.forEach(function (card) {
        var title = card.querySelector("h3 a");
        sections.push("### " + (title ? link(title) : text(card, "h3")));
        var summary = text(card, ".summary");
        if (summary) sections.push(summary);
        var sources = all(card, "li").map(function (item) {
          var meta = text(item, ".muted");
          return "- " + link(item.querySelector("a")) + (meta ? " — " + meta : "");
        });
        if (sources.length) sections.push(sources.join("\n"));
      });
    });
    return sections.join("\n\n") + "\n";
  }

  function topic() {
    var sections = ["# " + text(document, ".masthead h1")];
    var status = text(document, "[data-md-status]");
    if (status) sections.push("> " + status);
    sections.push("## Timeline");
    var timeline = all(document, ".timeline li").map(function (item) {
      var anchor = item.querySelector(".plain a");
      var point = text(item, ".muted");
      return "- **" + text(item, ".byline") + ":** " +
        (anchor ? link(anchor) : text(item, ".plain")) + (point ? " — " + point : "");
    });
    if (timeline.length) sections.push(timeline.join("\n"));
    return sections.join("\n\n") + "\n";
  }

  function fallback(markdown, button) {
    var field = document.createElement("textarea");
    field.className = "clipboard-buffer";
    field.value = markdown;
    field.readOnly = true;
    field.tabIndex = -1;
    document.body.appendChild(field);
    try {
      field.select();
      field.setSelectionRange(0, markdown.length);
      return document.execCommand("copy");
    } catch (error) {
      return false;
    } finally {
      document.body.removeChild(field);
      button.focus();
    }
  }

  all(document, "button[data-copy-md]").forEach(function (button) {
    var label = button.textContent;
    var timer;
    button.addEventListener("click", function () {
      var mode = button.getAttribute("data-copy-md");
      var markdown = mode === "weekly" ? weekly() : mode === "topic" ? topic() : briefing(mode === "top");
      function update(ok) {
        clearTimeout(timer);
        button.textContent = button.getAttribute(ok ? "data-copied" : "data-copy-error");
        timer = setTimeout(function () { button.textContent = label; }, 2000);
      }
      function alternative() { update(fallback(markdown, button)); }
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(markdown).then(function () { update(true); }, alternative);
      } else {
        alternative();
      }
    });
  });
})();
