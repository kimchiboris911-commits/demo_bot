/*!
 * BookingOS Liquid Glass integration
 * Integrates @sasivisvan/glass-morphism v1.0.2 with existing buttons.
 * Existing button geometry, typography and layout remain controlled by page CSS.
 */
(function () {
  "use strict";

  var TARGETS = "button, a.btn, a.hero-primary, a.hero-secondary, a[class*='cta'], .sticky a";
  var TINT_ALPHA = 0.88;
  var internalClassChanges = new WeakSet();

  function clearInternalChange(element) {
    var clear = function () { internalClassChanges.delete(element); };
    if (window.requestAnimationFrame) window.requestAnimationFrame(clear);
    else window.setTimeout(clear, 0);
  }

  function tintFor(color) {
    var match = String(color || "").match(/rgba?\(([^)]+)\)/i);
    if (!match) return "rgba(255,255,255,0.12)";
    var parts = match[1].split(",").map(function (part) { return Number.parseFloat(part.trim()); });
    if (parts.length < 3 || parts.slice(0, 3).some(function (n) { return !Number.isFinite(n); })) {
      return "rgba(255,255,255,0.12)";
    }
    var alpha = parts.length > 3 && Number.isFinite(parts[3]) ? parts[3] : 1;
    if (alpha <= 0.01) return "rgba(255,255,255,0.12)";
    return "rgba(" + Math.round(parts[0]) + "," + Math.round(parts[1]) + "," + Math.round(parts[2]) + "," + Math.max(0.08, Math.min(0.92, alpha * TINT_ALPHA)).toFixed(3) + ")";
  }

  function decorateOne(element) {
    if (!element || !element.classList || element.classList.contains("lg-button")) return false;
    var originalBackground = window.getComputedStyle(element).backgroundColor;
    element.style.setProperty("--lg-tint", tintFor(originalBackground));
    internalClassChanges.add(element);
    element.classList.add("lg-button");
    clearInternalChange(element);
    return true;
  }

  function refreshTint(element) {
    if (!element || internalClassChanges.has(element) || !element.classList.contains("lg-button")) return;
    internalClassChanges.add(element);
    element.classList.remove("lg-button");
    var originalBackground = window.getComputedStyle(element).backgroundColor;
    element.classList.add("lg-button");
    element.style.setProperty("--lg-tint", tintFor(originalBackground));
    clearInternalChange(element);
  }

  function decorate(root) {
    var changed = false;
    if (root && root.nodeType === 1 && root.matches && root.matches(TARGETS)) {
      changed = decorateOne(root) || changed;
    }
    if (root && root.querySelectorAll) {
      root.querySelectorAll(TARGETS).forEach(function (element) {
        changed = decorateOne(element) || changed;
      });
    }
    return changed;
  }

  function start() {
    if (!window.LiquidGlass || !document.body) return;

    var tintStyle = document.createElement("style");
    tintStyle.setAttribute("data-bookingos-liquid-glass", "true");
    tintStyle.textContent = "button.lg-button, a.lg-button { background-color: var(--lg-tint) !important; }";
    document.head.appendChild(tintStyle);

    decorate(document.body);
    window.LiquidGlass.init(document.body, { light: "pointer" });

    if (!window.MutationObserver) return;
    var observer = new MutationObserver(function (mutations) {
      var addedButton = false;
      mutations.forEach(function (mutation) {
        if (mutation.type === "attributes" && mutation.attributeName === "class") {
          refreshTint(mutation.target);
          return;
        }
        mutation.addedNodes.forEach(function (node) {
          if (node.nodeType === 1) addedButton = decorate(node) || addedButton;
        });
      });
      if (addedButton) window.LiquidGlass.initComponents(document.body);
    });
    observer.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["class"] });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start, { once: true });
  } else {
    start();
  }
})();
