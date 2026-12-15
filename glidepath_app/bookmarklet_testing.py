"""Test helpers: run a bookmarklet in Node against a stand-in page (#128, #188).

``run(code, body)`` evaluates a ``javascript:`` URL the way a browser does
(percent-decoded, then run) with a small fake DOM built from ``body``, a
list of element specs: ``{"tag", "role", "attrs", "text", "children"}``,
plain strings for text, and ``{"comment": "..."}`` for HTML comments. The
fake DOM supports the selectors the bookmarklets use: tag names, ``*``,
``.class`` and ``[attr=value]``, in comma lists. It records ``alert``,
``confirm`` (answered from ``confirms``, default OK), ``fetch`` URLs and
bodies (answered from ``responses``) and clipboard writes.

Tests that use it skip when ``node`` isn't on PATH (GitHub's runners have it).
"""
import html
import json
import re
import shutil
import subprocess

NODE = shutil.which('node')

HARNESS = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const out = {alerts: [], confirms: [], posts: [], urls: [], copied: []};
const answers = (input.confirms || []).slice();
class El {
  constructor(spec) {
    this.tagName = (spec.tag || 'div').toUpperCase();
    this.attrs = Object.assign({}, spec.attrs || {});
    if (spec.role) this.attrs.role = spec.role;
    this.ownText = spec.text || '';
    this.children = (spec.children || []).map(c =>
      typeof c === 'string' ? {text: c} : c.comment !== undefined ? {nodeValue: c.comment} : new El(c));
  }
  getAttribute(name) { return name in this.attrs ? String(this.attrs[name]) : null; }
  get textContent() {
    return this.ownText + this.children.map(c => c instanceof El ? c.textContent : (c.text || '')).join('');
  }
  matches(sel) {
    return sel.split(',').some(s => {
      s = s.trim();
      if (s === '*') return true;
      const a = s.match(/^\[([\w-]+)=["']?([^"'\]]+)["']?\]$/);
      if (a) return this.getAttribute(a[1]) === a[2];
      if (s[0] === '.') return (this.getAttribute('class') || '').split(/\s+/).includes(s.slice(1));
      return /^[a-z]+$/i.test(s) && this.tagName === s.toUpperCase();
    });
  }
  querySelectorAll(sel) {
    const found = [];
    const walk = el => el.children.forEach(c => {
      if (c instanceof El) { if (c.matches(sel)) found.push(c); walk(c); }
    });
    walk(this);
    return found;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
const doc = new El({tag: 'html', children: input.body});
doc.body = doc;
doc.createNodeIterator = () => {
  const comments = [];
  const walk = el => el.children.forEach(c => {
    if (c instanceof El) walk(c); else if (c.nodeValue !== undefined) comments.push(c);
  });
  walk(doc);
  let i = 0;
  return {nextNode() { return comments[i++] || null; }};
};
globalThis.document = doc;
globalThis.NodeFilter = {SHOW_COMMENT: 128};
globalThis.location = {pathname: input.path || '/'};
globalThis.alert = m => out.alerts.push(String(m));
globalThis.confirm = m => { out.confirms.push(String(m)); return answers.length ? answers.shift() : true; };
globalThis.fetch = (url, opts) => {
  out.urls.push(url);
  out.posts.push(JSON.parse(opts.body));
  const reply = (input.responses || []).length ? input.responses.shift()
    : JSON.parse(opts.body).preview ? {ok: true, preview: true} : {ok: true, matched: 1};
  return Promise.resolve({json: () => Promise.resolve(reply)});
};
Object.defineProperty(globalThis, 'navigator', {value: {clipboard: {writeText: t => {
  out.copied.push(t); return Promise.resolve(); }}}});
globalThis.window = {prompt: (_m, t) => out.copied.push(t)};
(0, eval)(decodeURIComponent(input.code));
setTimeout(() => process.stdout.write(JSON.stringify(out)), 50);
"""


def run(code, body, confirms=(), responses=(), path='/'):
    """``responses`` answer the fetches in order; after them a preview gets
    {ok, preview} and anything else {ok, matched: 1}."""
    proc = subprocess.run(
        [NODE, '-e', HARNESS],
        input=json.dumps({'code': code, 'body': body, 'confirms': list(confirms),
                          'responses': list(responses), 'path': path}),
        capture_output=True, text=True, timeout=30)
    if proc.returncode:
        raise AssertionError(f'node failed: {proc.stderr}')
    return json.loads(proc.stdout)


def page_code(page_html, element_id):
    """A bookmarklet's code as a browser reads it from the page's textarea."""
    match = re.search(rf'id="{element_id}"[^>]*>(.*?)</textarea>', page_html, re.S)
    return html.unescape(match.group(1)) if match else None


def code_string(code, var):
    """The value of ``var X="..."`` in a bookmarklet, JavaScript escapes decoded."""
    if code is None:
        return None
    match = re.search(rf'\b{var}="((?:[^"\\]|\\.)*)"', code.replace('%25', '%'))
    return json.loads('"' + match.group(1) + '"') if match else None
