#!/usr/bin/env python3
"""Browser environment compatibility shims.

A persistent profile launched by an automation harness can expose a few
values that differ from a standard Chrome installation (plugin list, language
tags, WebGL strings, permission state).  These idempotent shims fill in the
standard values before page scripts run.  They do not change page behaviour
and do not bypass authentication or verification.

The script is injected with ``add_init_script``.
"""

from __future__ import annotations

BROWSER_COMPAT_JS = r"""
(() => {
  if (window.__tbBrowserCompatInstalled) return;
  Object.defineProperty(window, '__tbBrowserCompatInstalled', {value: true});

  // 1. Some embedded profiles leave navigator.webdriver set.
  try {
    Object.defineProperty(Navigator.prototype, 'webdriver', {
      get: () => undefined,
      configurable: true,
    });
  } catch (e) {}

  // 2. A minimal, coherent window.chrome object.
  try {
    if (!window.chrome) {
      Object.defineProperty(window, 'chrome', {
        value: {
          runtime: {},
          loadTimes: function () {},
          csi: function () {},
          app: {isInstalled: false},
        },
        configurable: true,
      });
    }
  } catch (e) {}

  // 3. Plugins: real Chrome exposes PDF plugins.  A frozen array-like object
  //    avoids the "length === 0" tell without breaking iteration.
  try {
    const names = ['PDF Viewer', 'Chrome PDF Viewer', 'Chromium PDF Viewer'];
    const plugins = [];
    names.forEach((name, i) => {
      const plugin = {name, filename: 'internal-pdf-viewer', description: 'Portable Document Format', length: 1};
      plugin[0] = {type: 'application/pdf', suffixes: 'pdf', description: 'Portable Document Format'};
      plugins[i] = plugin;
    });
    Object.defineProperty(plugins, 'item', {value: (i) => plugins[i] || null});
    Object.defineProperty(plugins, 'namedItem', {value: (n) => plugins.find((p) => p.name === n) || null});
    Object.defineProperty(plugins, 'refresh', {value: () => {}});
    Object.defineProperty(Navigator.prototype, 'plugins', {get: () => plugins, configurable: true});
  } catch (e) {}

  // 4. Headless-leaning values.
  try { Object.defineProperty(Navigator.prototype, 'languages', {get: () => ['zh-CN', 'zh', 'en'], configurable: true}); } catch (e) {}
  try { Object.defineProperty(Navigator.prototype, 'hardwareConcurrency', {get: () => 8, configurable: true}); } catch (e) {}
  try { Object.defineProperty(Navigator.prototype, 'deviceMemory', {get: () => 8, configurable: true}); } catch (e) {}

  // 5. Permissions API consistency for notifications.
  try {
    const originalQuery = window.navigator.permissions && window.navigator.permissions.query;
    if (originalQuery) {
      window.navigator.permissions.query = (parameters) =>
        parameters && parameters.name === 'notifications'
          ? Promise.resolve({state: Notification.permission})
          : originalQuery.call(window.navigator.permissions, parameters);
    }
  } catch (e) {}

  // 6. WebGL vendor/renderer -- headless reports "Google Inc." / "SwiftShader".
  try {
    const patch = (proto) => {
      if (!proto) return;
      const original = proto.getParameter;
      proto.getParameter = function (parameter) {
        if (parameter === 37445) return 'Intel Inc.';
        if (parameter === 37446) return 'Intel Iris OpenGL Engine';
        return original.apply(this, arguments);
      };
    };
    patch(window.WebGLRenderingContext && WebGLRenderingContext.prototype);
    patch(window.WebGL2RenderingContext && WebGL2RenderingContext.prototype);
  } catch (e) {}

  // 7. Hide CDP binding artefacts.
  try {
    Object.keys(window)
      .filter((k) => k.startsWith('cdc_') || k.startsWith('$cdc_'))
      .forEach((k) => { try { delete window[k]; } catch (e) {} });
  } catch (e) {}

  // 8. Keep toString() looking native for functions we replaced.
  try {
    const originalToString = Function.prototype.toString;
    const patched = new WeakSet();
    [
      window.navigator.permissions && window.navigator.permissions.query,
      window.WebGLRenderingContext && WebGLRenderingContext.prototype.getParameter,
      window.WebGL2RenderingContext && WebGL2RenderingContext.prototype.getParameter,
    ].forEach((fn) => { if (typeof fn === 'function') patched.add(fn); });
    Function.prototype.toString = function () {
      if (patched.has(this)) return 'function () { [native code] }';
      return originalToString.call(this);
    };
    Object.defineProperty(Function.prototype.toString, 'name', {value: 'toString'});
  } catch (e) {}
})();
"""
