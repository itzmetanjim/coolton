/*
 * coolton's message composer: a small rich-text editor that speaks markdown.
 *
 * You can format with the toolbar (or its shortcuts), or just type markdown and it
 * turns into formatting as you go: **bold**, _italic_ or *italic*, ~~strike~~ or ~strike~,
 * `code`, and at the start of a line "- " / "* " (bullets), "1. " (numbers), "> " (quote)
 * and ``` (code block). What gets sent is always markdown (toMarkdown), so the server and
 * coolton see exactly what a person would have typed.
 *
 * Enter sends, Shift+Enter starts a new line (a new item in a list). In a code block Enter
 * adds a line, Enter on an empty last line leaves the block, and Ctrl/Cmd+Enter sends.
 */
(function () {
  'use strict';

  const ZWSP = '​'; // keeps the caret out of a just-closed inline element; never serialized
  const BLOCK_TAGS = new Set(['DIV', 'P', 'UL', 'OL', 'LI', 'BLOCKQUOTE', 'PRE', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6']);
  const ALLOWED_TAGS = ['b', 'strong', 'i', 'em', 's', 'strike', 'del', 'code', 'a', 'br', 'div', 'p',
    'ul', 'ol', 'li', 'blockquote', 'pre', 'span'];

  function safeHref(url) {
    try {
      const u = new URL(url, window.location.href);
      return u.protocol === 'http:' || u.protocol === 'https:' || u.protocol === 'mailto:' ? u.href : '';
    } catch (e) {
      return '';
    }
  }

  // --- markdown out ----------------------------------------------------------------------

  // A code block's text: browsers put its line breaks in as <br> (or a <div> per line).
  function preText(node) {
    let out = '';
    for (const child of node.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) out += child.nodeValue;
      else if (child.nodeName === 'BR') out += '\n';
      else if (child.nodeType === Node.ELEMENT_NODE) {
        const inner = preText(child);
        out += BLOCK_TAGS.has(child.tagName) && out && !out.endsWith('\n') ? `\n${inner}` : inner;
      }
    }
    return out.replace(/\u200B/g, '');
  }

  function wrapInline(inner, marker) {
    const m = inner.match(/^(\s*)([\s\S]*?)(\s*)$/);
    if (!m[2]) return inner;
    return `${m[1]}${marker}${m[2]}${marker}${m[3]}`;
  }

  function codeSpan(text) {
    const t = text.replace(/​/g, '');
    if (!t) return '';
    const longest = Math.max(0, ...(t.match(/`+/g) || []).map((s) => s.length));
    const fence = '`'.repeat(longest + 1);
    const pad = t.startsWith('`') || t.endsWith('`') ? ' ' : '';
    return `${fence}${pad}${t}${pad}${fence}`;
  }

  function inlineMarkdown(node) {
    let out = '';
    for (const child of node.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) {
        out += child.nodeValue.replace(/​/g, '').replace(/ /g, ' ');
        continue;
      }
      if (child.nodeType !== Node.ELEMENT_NODE) continue;
      const tag = child.tagName;
      if (tag === 'BR') { out += '\n'; continue; }
      if (BLOCK_TAGS.has(tag)) { out += '\n' + blockMarkdown(child).join('\n') + '\n'; continue; }
      if (tag === 'CODE') { out += codeSpan(child.textContent); continue; }
      const inner = inlineMarkdown(child);
      if (tag === 'B' || tag === 'STRONG') out += wrapInline(inner, '**');
      else if (tag === 'I' || tag === 'EM') out += wrapInline(inner, '_');
      else if (tag === 'S' || tag === 'STRIKE' || tag === 'DEL') out += wrapInline(inner, '~~');
      else if (tag === 'A') {
        const href = safeHref(child.getAttribute('href') || '');
        out += href && inner.trim() ? `[${inner}](${href})` : inner;
      } else if (tag === 'SPAN') {
        const style = child.getAttribute('style') || '';
        let s = inner;
        if (/font-weight:\s*(bold|[6-9]00)/.test(style)) s = wrapInline(s, '**');
        if (/font-style:\s*italic/.test(style)) s = wrapInline(s, '_');
        if (/line-through/.test(style)) s = wrapInline(s, '~~');
        out += s;
      } else out += inner;
    }
    return out;
  }

  function indent(lines, prefix, firstPrefix) {
    return lines.map((line, i) => (i === 0 ? firstPrefix : prefix) + line);
  }

  // A block's markdown as lines. Lists, quotes and code blocks are kept apart from
  // whatever follows by a blank line, or the next line would run on into them.
  function blockMarkdown(container) {
    const lines = [];
    let inline = null; // a run of inline content not yet flushed into a line
    let lastWasSeparated = false;
    let lastQuote = false;

    const flush = () => {
      if (inline === null) return;
      const text = inlineMarkdown(inline);
      for (const l of text.split('\n')) lines.push(l);
      inline = null;
      lastWasSeparated = false;
    };
    const separated = (blockLines) => {
      if (lines.length && lines[lines.length - 1] !== '') lines.push('');
      lines.push(...blockLines);
      lastWasSeparated = true;
    };

    for (const child of container.childNodes) {
      const tag = child.nodeType === Node.ELEMENT_NODE ? child.tagName : '';
      if (tag !== 'BLOCKQUOTE') lastQuote = false;
      if (!BLOCK_TAGS.has(tag)) {
        if (lastWasSeparated && lines[lines.length - 1] !== '') lines.push('');
        if (inline === null) inline = document.createElement('span');
        inline.appendChild(child.cloneNode(true));
        continue;
      }
      flush();
      if (lastWasSeparated && tag !== 'UL' && tag !== 'OL' && tag !== 'BLOCKQUOTE' && tag !== 'PRE'
          && lines[lines.length - 1] !== '') {
        lines.push('');
      }
      if (tag === 'UL' || tag === 'OL') {
        const items = [];
        let n = 1;
        for (const li of child.children) {
          if (li.tagName !== 'LI') continue;
          const marker = tag === 'OL' ? `${n++}. ` : '- ';
          const body = blockMarkdown(li);
          items.push(...indent(body.length ? body : [''], ' '.repeat(marker.length), marker));
        }
        separated(items);
      } else if (tag === 'BLOCKQUOTE') {
        const inner = blockMarkdown(child);
        while (inner.length && !inner[inner.length - 1].trim()) inner.pop();
        while (inner.length && !inner[0].trim()) inner.shift();
        if (inner.length) {
          const quoted = inner.map((l) => (l ? `> ${l}` : '>'));
          // Quote lines next to each other are one quote, not several.
          if (lastQuote && lines.length && lines[lines.length - 1].startsWith('>')) lines.push(...quoted);
          else separated(quoted);
          lastQuote = true;
          continue;
        }
      } else if (tag === 'PRE') {
        const code = preText(child).replace(/\n$/, '');
        const longest = Math.max(2, ...(code.match(/`{3,}/g) || []).map((s) => s.length));
        const fence = '`'.repeat(longest + 1);
        separated([fence, ...code.split('\n'), fence]);
      } else {
        const inner = blockMarkdown(child);
        lines.push(...(inner.length ? inner : ['']));
        lastWasSeparated = false;
      }
    }
    flush();
    return lines;
  }

  function toMarkdown(root) {
    const lines = blockMarkdown(root);
    while (lines.length && !lines[lines.length - 1].trim()) lines.pop();
    while (lines.length && !lines[0].trim()) lines.shift();
    return lines.join('\n');
  }

  // --- selection helpers ------------------------------------------------------------------

  function closest(node, root, test) {
    for (let n = node; n && n !== root; n = n.parentNode) {
      if (n.nodeType === Node.ELEMENT_NODE && test(n)) return n;
    }
    return null;
  }

  function placeCaretAfter(el) {
    const text = document.createTextNode(ZWSP);
    el.after(text);
    const sel = window.getSelection();
    const range = document.createRange();
    range.setStart(text, 1);
    range.collapse(true);
    sel.removeAllRanges();
    sel.addRange(range);
  }

  function placeCaretAtEnd(root) {
    const range = document.createRange();
    range.selectNodeContents(root);
    range.collapse(false);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
  }

  // --- the editor -------------------------------------------------------------------------

  function createEditor(root, toolbar, opts) {
    const options = opts || {};
    const changeListeners = [];
    const emitChange = () => { for (const cb of changeListeners) cb(); refreshEmpty(); };

    try { document.execCommand('defaultParagraphSeparator', false, 'div'); } catch (e) { /* older browsers */ }
    try { document.execCommand('styleWithCSS', false, false); } catch (e) { /* older browsers */ }

    function refreshEmpty() {
      const empty = !root.textContent.replace(/​/g, '').trim()
        && !root.querySelector('li, pre, blockquote, img');
      root.classList.toggle('is-empty', empty);
    }

    function selectionInside() {
      const sel = window.getSelection();
      if (!sel.rangeCount) return null;
      const range = sel.getRangeAt(0);
      return root.contains(range.commonAncestorContainer) ? range : null;
    }

    function inside(tagNames) {
      const range = selectionInside();
      if (!range) return null;
      return closest(range.startContainer, root, (n) => tagNames.includes(n.tagName));
    }

    // Inline markdown typed straight in: the marker just typed closes it.
    const INLINE_RULES = [
      { re: /\*\*([^*\n]+)\*\*$/, tag: 'strong' },
      { re: /__([^_\n]+)__$/, tag: 'strong' },
      { re: /(?:^|[^*\w])\*([^*\s][^*\n]*?)\*$/, tag: 'em', lead: true },
      { re: /(?:^|[^_\w])_([^_\s][^_\n]*?)_$/, tag: 'em', lead: true },
      { re: /~~([^~\n]+)~~$/, tag: 's' },
      { re: /(?:^|[^~\w])~([^~\s][^~\n]*?)~$/, tag: 's', lead: true },
      { re: /`([^`\n]+)`$/, tag: 'code' },
    ];

    function applyInlineRules() {
      const range = selectionInside();
      if (!range || !range.collapsed) return false;
      const node = range.startContainer;
      if (node.nodeType !== Node.TEXT_NODE) return false;
      if (closest(node, root, (n) => n.tagName === 'CODE' || n.tagName === 'PRE')) return false;
      const before = node.nodeValue.slice(0, range.startOffset);
      for (const rule of INLINE_RULES) {
        const m = before.match(rule.re);
        if (!m || !m[1].replace(/​/g, '').trim()) continue;
        let start = m.index;
        if (rule.lead && m[0].length > m[1].length + 2) start += 1; // the char before the opener stays
        const r = document.createRange();
        r.setStart(node, start);
        r.setEnd(node, range.startOffset);
        r.deleteContents();
        const el = document.createElement(rule.tag);
        el.textContent = m[1];
        r.insertNode(el);
        placeCaretAfter(el);
        return true;
      }
      return false;
    }

    // Block markdown at the start of a line, triggered by the space (or third backtick).
    function lineStartText(range) {
      const block = closest(range.startContainer, root, (n) => BLOCK_TAGS.has(n.tagName)) || root;
      const r = document.createRange();
      r.setStart(block, 0);
      r.setEnd(range.startContainer, range.startOffset);
      return { block, text: r.toString().replace(/​/g, '') };
    }

    function clearLineStart(range, length) {
      const node = range.startContainer;
      if (node.nodeType !== Node.TEXT_NODE || range.startOffset < length) return false;
      const r = document.createRange();
      r.setStart(node, range.startOffset - length);
      r.setEnd(node, range.startOffset);
      r.deleteContents();
      if (!node.nodeValue) node.parentNode && node.parentNode.insertBefore(document.createElement('br'), node);
      return true;
    }

    function applyBlockRules() {
      const range = selectionInside();
      if (!range || !range.collapsed) return false;
      if (closest(range.startContainer, root, (n) => n.tagName === 'PRE' || n.tagName === 'LI')) return false;
      const { text } = lineStartText(range);
      const rules = [
        { match: /^[-*] $/, run: () => document.execCommand('insertUnorderedList') },
        { match: /^1[.)] $/, run: () => document.execCommand('insertOrderedList') },
        { match: /^> $/, run: () => document.execCommand('formatBlock', false, 'blockquote') },
        { match: /^```$/, run: () => document.execCommand('formatBlock', false, 'pre') },
      ];
      for (const rule of rules) {
        if (!rule.match.test(text)) continue;
        if (!clearLineStart(range, text.length)) return false;
        rule.run();
        return true;
      }
      return false;
    }

    // --- toolbar -----------------------------------------------------------------------

    function toggleInlineCode() {
      const code = inside(['CODE']);
      const range = selectionInside();
      if (!range) return;
      if (code) { // unwrap
        const text = document.createTextNode(code.textContent);
        code.replaceWith(text);
        return;
      }
      const el = document.createElement('code');
      if (range.collapsed) {
        el.textContent = ZWSP;
        range.insertNode(el);
        const r = document.createRange();
        r.setStart(el.firstChild, 1);
        r.collapse(true);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(r);
      } else {
        el.textContent = range.toString();
        range.deleteContents();
        range.insertNode(el);
        placeCaretAfter(el);
      }
    }

    function toggleBlock(tag) {
      const current = inside([tag.toUpperCase()]);
      document.execCommand('formatBlock', false, current ? 'div' : tag);
    }

    // The link popover: text (prefilled from the selection) and address.
    const popover = toolbar.querySelector('.link-popover');
    const linkText = toolbar.querySelector('#linkText');
    const linkUrl = toolbar.querySelector('#linkUrl');
    const linkSave = toolbar.querySelector('#linkSave');
    let savedRange = null;

    function openLinkPopover() {
      const range = selectionInside();
      savedRange = range ? range.cloneRange() : null;
      const existing = inside(['A']);
      linkText.value = existing ? existing.textContent : (range ? range.toString() : '');
      linkUrl.value = existing ? existing.getAttribute('href') || '' : '';
      popover.hidden = false;
      (linkText.value ? linkUrl : linkText).focus();
    }

    function closeLinkPopover(restore) {
      popover.hidden = true;
      if (restore && savedRange) {
        root.focus();
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(savedRange);
      }
    }

    function saveLink() {
      const href = safeHref(linkUrl.value.trim().match(/^[a-z]+:/i) ? linkUrl.value.trim() : `https://${linkUrl.value.trim()}`);
      const text = linkText.value.trim() || linkUrl.value.trim();
      closeLinkPopover(true);
      if (!href || !text) return;
      const range = selectionInside() || (() => { placeCaretAtEnd(root); return selectionInside(); })();
      const existing = inside(['A']);
      const a = document.createElement('a');
      a.href = href;
      a.textContent = text;
      if (existing) existing.replaceWith(a);
      else { range.deleteContents(); range.insertNode(a); }
      placeCaretAfter(a);
      emitChange();
    }

    linkSave.addEventListener('click', saveLink);
    for (const field of [linkText, linkUrl]) {
      field.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); saveLink(); }
        if (e.key === 'Escape') { e.preventDefault(); closeLinkPopover(true); }
      });
    }

    function runFormat(format) {
      if (format !== 'link') root.focus();
      if (!selectionInside() && format !== 'link') placeCaretAtEnd(root);
      switch (format) {
        case 'bold': document.execCommand('bold'); break;
        case 'italic': document.execCommand('italic'); break;
        case 'strike': document.execCommand('strikeThrough'); break;
        case 'code': toggleInlineCode(); break;
        case 'link': openLinkPopover(); return;
        case 'ul': document.execCommand('insertUnorderedList'); break;
        case 'ol': document.execCommand('insertOrderedList'); break;
        case 'quote': toggleBlock('blockquote'); break;
        case 'codeblock': toggleBlock('pre'); break;
        default: return;
      }
      emitChange();
      refreshToolbar();
    }

    toolbar.querySelectorAll('.fmt-btn').forEach((btn) => {
      // Keep the editor's selection: a click would otherwise blur it first.
      btn.addEventListener('mousedown', (e) => e.preventDefault());
      btn.addEventListener('click', () => runFormat(btn.dataset.format));
    });

    function refreshToolbar() {
      const range = selectionInside();
      const state = (cmd) => { try { return range ? document.queryCommandState(cmd) : false; } catch (e) { return false; } };
      const pressed = {
        bold: state('bold'),
        italic: state('italic'),
        strike: state('strikeThrough'),
        code: !!inside(['CODE']),
        link: !!inside(['A']),
        ul: !!inside(['UL']),
        ol: !!inside(['OL']),
        quote: !!inside(['BLOCKQUOTE']),
        codeblock: !!inside(['PRE']),
      };
      toolbar.querySelectorAll('.fmt-btn').forEach((btn) => {
        btn.setAttribute('aria-pressed', pressed[btn.dataset.format] ? 'true' : 'false');
      });
    }
    document.addEventListener('selectionchange', refreshToolbar);

    // --- keys, typing, paste ---------------------------------------------------------------

    // The text of the line the caret is on, within its nearest block.
    function currentLineText() {
      const range = selectionInside();
      if (!range) return '';
      const block = closest(range.startContainer, root, (n) => BLOCK_TAGS.has(n.tagName)) || root;
      return block.textContent.replace(/\u200B/g, '').trim();
    }

    function leaveCodeBlockIfEmptyLine() {
      const pre = inside(['PRE']);
      const range = selectionInside();
      if (!pre || !range || !range.collapsed) return false;
      const after = document.createRange();
      after.setStart(range.startContainer, range.startOffset);
      after.setEnd(pre, pre.childNodes.length);
      const before = document.createRange();
      before.setStart(pre, 0);
      before.setEnd(range.startContainer, range.startOffset);
      const textBefore = preText(before.cloneContents());
      if (preText(after.cloneContents()).replace(/\n+$/, '') !== '' || !textBefore.endsWith('\n')) return false;
      pre.textContent = textBefore.replace(/\n+$/, '');
      const line = document.createElement('div');
      line.appendChild(document.createElement('br'));
      pre.after(line);
      const r = document.createRange();
      r.setStart(line, 0);
      r.collapse(true);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(r);
      return true;
    }

    root.addEventListener('keydown', (e) => {
      const mod = e.metaKey || e.ctrlKey;
      if (e.key === 'Enter' && !e.isComposing) {
        if (inside(['PRE']) && !mod) {
          e.preventDefault();
          if (!leaveCodeBlockIfEmptyLine()) document.execCommand('insertText', false, '\n');
          emitChange();
          return;
        }
        if (e.shiftKey) {
          e.preventDefault();
          // On an empty quote line, Shift+Enter leaves the quote (like an empty list item).
          const quote = inside(['BLOCKQUOTE']);
          if (quote && !inside(['LI']) && !currentLineText()) document.execCommand('formatBlock', false, 'div');
          else document.execCommand('insertParagraph');
          emitChange();
          return;
        }
        e.preventDefault();
        if (options.onSubmit) options.onSubmit();
        return;
      }
      if (mod && !e.altKey) {
        const key = e.key.toLowerCase();
        const shortcut = { b: 'bold', i: 'italic', e: 'code', k: 'link' }[key];
        if (shortcut && !e.shiftKey) { e.preventDefault(); runFormat(shortcut); return; }
        if (key === 'x' && e.shiftKey) { e.preventDefault(); runFormat('strike'); return; }
        if (key === 'u') { e.preventDefault(); return; } // no underline in markdown
      }
      // Backspace at the very start of a quote or code block turns it back into a line.
      if (e.key === 'Backspace') {
        const block = inside(['BLOCKQUOTE', 'PRE']);
        const range = selectionInside();
        if (block && range && range.collapsed) {
          const r = document.createRange();
          r.setStart(block, 0);
          r.setEnd(range.startContainer, range.startOffset);
          if (!r.toString().replace(/​/g, '')) {
            e.preventDefault();
            document.execCommand('formatBlock', false, 'div');
            emitChange();
          }
        }
      }
    });

    root.addEventListener('input', (e) => {
      if (e.inputType === 'insertText' && e.data) {
        const last = e.data.slice(-1);
        // Line-start shortcuts run execCommand, which Chrome ignores inside an input
        // event another execCommand caused (a paste, a programmatic insert): so, just after.
        if (last === ' ' || last === '`') setTimeout(() => { if (applyBlockRules()) emitChange(); }, 0);
        if (/[*_~`]/.test(last)) applyInlineRules();
      }
      emitChange();
    });

    root.addEventListener('paste', (e) => {
      const data = e.clipboardData;
      if (!data) return;
      const files = Array.from(data.files || []);
      if (files.length) {
        e.preventDefault();
        if (options.onFiles) options.onFiles(files);
        return;
      }
      // Plain text only: pasted markdown stays markdown, and pages' styling stays out.
      e.preventDefault();
      const text = data.getData('text/plain');
      if (text) document.execCommand('insertText', false, text);
      emitChange();
    });

    root.addEventListener('drop', (e) => {
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) return; // the composer handles files
      const text = e.dataTransfer && e.dataTransfer.getData('text/plain');
      if (!text) return;
      e.preventDefault();
      if (document.caretRangeFromPoint) {
        const r = document.caretRangeFromPoint(e.clientX, e.clientY);
        if (r) { const sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(r); }
      }
      document.execCommand('insertText', false, text);
      emitChange();
    });

    // Links in the editor open nothing: clicking one is for editing it.
    root.addEventListener('click', (e) => {
      if (e.target.closest && e.target.closest('a')) e.preventDefault();
    });

    refreshEmpty();

    return {
      toMarkdown: () => toMarkdown(root),
      isEmpty: () => !toMarkdown(root).trim(),
      getHTML: () => root.innerHTML,
      setHTML(html) {
        root.innerHTML = window.DOMPurify
          ? DOMPurify.sanitize(html || '', { ALLOWED_TAGS, ALLOWED_ATTR: ['href'] })
          : '';
        refreshEmpty();
      },
      clear() { root.innerHTML = ''; refreshEmpty(); closeLinkPopover(false); },
      focus(atEnd) { root.focus(); if (atEnd) placeCaretAtEnd(root); },
      onChange(cb) { changeListeners.push(cb); },
    };
  }

  window.CooltonEditor = { createEditor, toMarkdown };
})();
