const copyButtons = document.querySelectorAll("[data-copy]");

// Interactive demo lives in an overlay. Only the close button closes it;
// the backdrop and Escape do not.
(() => {
  const modal = document.getElementById("demoModal");
  const shell = modal ? modal.querySelector(".demo-modal-shell") : null;
  const frame = document.getElementById("demoFrame");
  const closeButton = document.getElementById("demoModalClose");
  const triggers = document.querySelectorAll("[data-demo-open]");
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let lastFocus = null;
  let closeTimer = null;
  let readyTimer = null;
  let frameLoaded = false;
  let openedAt = 0;
  let loadTimer = null;

  if (!modal || !shell || !frame || !closeButton) return;

  function revealFrame() {
    if (modal.hidden || modal.classList.contains("is-closing")) return;
    modal.classList.add("is-ready");
  }

  function scheduleReveal(delay) {
    clearTimeout(readyTimer);
    readyTimer = window.setTimeout(revealFrame, reduceMotion.matches ? 0 : delay);
  }

  frame.addEventListener("load", () => {
    frameLoaded = true;
    if (modal.hidden || modal.classList.contains("is-closing")) return;
    if (modal.classList.contains("is-ready")) return;
    const elapsed = performance.now() - openedAt;
    scheduleReveal(Math.max(0, 700 - elapsed));
  });

  function openDemo(event) {
    if (event) {
      if (event.button && event.button !== 0) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
    }

    if (!modal.hidden && modal.classList.contains("is-open")) return;

    lastFocus = document.activeElement;
    const firstOpen = !frame.getAttribute("src");
    if (firstOpen) {
      openedAt = performance.now();
      clearTimeout(loadTimer);
      loadTimer = window.setTimeout(() => {
        if (!frame.getAttribute("src")) {
          frame.src = frame.dataset.src || "demo/index.html";
        }
      }, reduceMotion.matches ? 0 : 420);
    }

    clearTimeout(closeTimer);
    modal.classList.remove("is-open", "is-closing");
    modal.hidden = false;
    document.body.classList.add("demo-open");
    if (window.siteLenis) window.siteLenis.stop();

    // Flush the initial styles so the opening transition starts from them.
    void modal.offsetWidth;
    modal.classList.add("is-open");
    shell.focus({ preventScroll: true });

    if (frameLoaded && !modal.classList.contains("is-ready")) {
      scheduleReveal(320);
    }
  }

  function closeDemo() {
    if (modal.hidden || modal.classList.contains("is-closing")) return;
    clearTimeout(readyTimer);
    clearTimeout(loadTimer);
    modal.classList.add("is-closing");
    modal.classList.remove("is-open");
    closeTimer = window.setTimeout(() => {
      modal.hidden = true;
      modal.classList.remove("is-closing");
      document.body.classList.remove("demo-open");
      if (window.siteLenis) window.siteLenis.start();
      if (lastFocus && typeof lastFocus.focus === "function") {
        lastFocus.focus({ preventScroll: true });
      }
      lastFocus = null;
    }, reduceMotion.matches ? 20 : 260);
  }

  triggers.forEach((trigger) => trigger.addEventListener("click", openDemo));
  closeButton.addEventListener("click", closeDemo);
})();

copyButtons.forEach((button) => {
  button.addEventListener("click", async () => {
    const text = button.getAttribute("data-copy") || "";
    const label = button.querySelector("span");
    const previous = label ? label.textContent : "";

    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        const field = document.createElement("textarea");
        field.value = text;
        field.setAttribute("readonly", "");
        field.style.position = "fixed";
        field.style.opacity = "0";
        document.body.appendChild(field);
        field.select();
        document.execCommand("copy");
        field.remove();
      }

      if (label) label.textContent = "Скопировано";
      window.setTimeout(() => {
        if (label) label.textContent = previous;
      }, 1600);
    } catch {
      if (label) label.textContent = "Не удалось";
      window.setTimeout(() => {
        if (label) label.textContent = previous;
      }, 1600);
    }
  });
});

(() => {
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  // Smooth wheel scrolling. Native touch scrolling stays untouched.
  if (window.Lenis && !reduceMotion.matches) {
    const lenis = new Lenis({
      lerp: 0.1,
      smoothWheel: true,
      syncTouch: false,
      anchors: true,
      autoRaf: true,
    });
    window.siteLenis = lenis;
  }

  const header = document.querySelector(".site-header");
  if (header) {
    const updateHeader = () => {
      header.classList.toggle("is-scrolled", window.scrollY > 8);
    };
    updateHeader();
    window.addEventListener("scroll", updateHeader, { passive: true });
  }

  // Mobile navigation.
  const navToggle = document.querySelector(".nav-toggle");
  const mobileNav = document.getElementById("mobileNav");
  if (navToggle && mobileNav) {
    const setMenu = (open) => {
      navToggle.setAttribute("aria-expanded", String(open));
      navToggle.setAttribute("aria-label", open ? "Закрыть меню" : "Открыть меню");
      mobileNav.hidden = !open;
    };

    navToggle.addEventListener("click", (event) => {
      event.stopPropagation();
      setMenu(mobileNav.hidden);
    });

    mobileNav.querySelectorAll("a").forEach((link) => {
      link.addEventListener("click", () => setMenu(false));
    });

    document.addEventListener("pointerdown", (event) => {
      if (mobileNav.hidden) return;
      if (mobileNav.contains(event.target) || navToggle.contains(event.target)) return;
      setMenu(false);
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !mobileNav.hidden) setMenu(false);
    });

    window.addEventListener("resize", () => {
      if (window.innerWidth > 760 && !mobileNav.hidden) setMenu(false);
    });
  }

  // GitHub identity in the header. Local avatar is the fallback.
  const profile = document.querySelector(".github-profile");
  const avatar = document.querySelector("[data-github-avatar]");
  const handle = document.querySelector("[data-github-handle]");
  if (profile && avatar && handle) {
    avatar.addEventListener("error", () => {
      avatar.src = "assets/github-avatar.png";
    });

    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 4500);
    fetch("https://api.github.com/users/mdxxl", {
      headers: { Accept: "application/vnd.github+json" },
      signal: controller.signal,
    })
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => {
        if (!data) return;
        if (data.avatar_url) avatar.src = data.avatar_url;
        if (data.login) {
          handle.textContent = `@${data.login}`;
          profile.setAttribute("aria-label", `GitHub профиль ${data.login}`);
          profile.setAttribute("title", `GitHub профиль ${data.login}`);
        }
      })
      .catch(() => {})
      .finally(() => window.clearTimeout(timeout));
  }

  // One quiet entrance per section, triggered when the section enters view.
  if (window.Motion && !reduceMotion.matches && "IntersectionObserver" in window) {
    const { animate } = window.Motion;
    const groups = [
      { root: ".how", items: [".how .section-head", ".how .step"], stagger: 0.06 },
      { root: ".modules", items: [".modules .section-head", ".modules .module-card"], stagger: 0.045 },
      { root: ".stack-section", items: [".stack-section .stack-head", ".stack-section .stack-item"], stagger: 0.045 },
      { root: ".start-section", items: [".start-section .start-copy", ".start-section .terminal-card"], stagger: 0.06 },
    ];

    const finish = (element) => {
      element.style.removeProperty("opacity");
      element.style.removeProperty("transform");
    };

    try {
      groups.forEach(({ root, items, stagger }) => {
        const section = document.querySelector(root);
        if (!section) return;

        const targets = Array.from(section.querySelectorAll(items.join(",")));
        if (!targets.length) return;

        // Sections already on screen at load stay untouched.
        if (section.getBoundingClientRect().top < window.innerHeight * 0.92) return;

        targets.forEach((element) => {
          element.style.opacity = "0";
          element.style.transform = "translateY(16px)";
        });

        const observer = new IntersectionObserver(
          (entries) => {
            entries.forEach((entry) => {
              if (!entry.isIntersecting) return;
              observer.disconnect();

              targets.forEach((element, index) => {
                const controls = animate(
                  element,
                  {
                    opacity: [0, 1],
                    y: [16, 0],
                  },
                  {
                    duration: 0.7,
                    delay: Math.min(index * stagger, 0.24),
                    ease: [0.22, 1, 0.36, 1],
                  }
                );
                const delay = Math.min(index * stagger, 0.24);
                if (controls && controls.finished) {
                  controls.finished.then(() => finish(element)).catch(() => finish(element));
                }
                window.setTimeout(() => finish(element), 900 + delay * 1000);
              });
            });
          },
          { threshold: 0.08, rootMargin: "0px 0px -6% 0px" }
        );

        observer.observe(section);
      });
    } catch {
      document.querySelectorAll('[style*="translateY(16px)"]').forEach(finish);
    }
  }
})();

(() => {
  const grid = document.querySelector(".ambient-grid");
  if (!grid) return;

  const finePointer = window.matchMedia("(pointer: fine)");
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  if (!finePointer.matches || reduceMotion.matches) return;

  let frame = 0;
  let nextX = 0;
  let nextY = 0;

  const apply = () => {
    frame = 0;
    grid.style.transform = `translate3d(${nextX.toFixed(2)}px, ${nextY.toFixed(2)}px, 0)`;
  };

  const move = (event) => {
    nextX = (event.clientX / window.innerWidth - 0.5) * -6;
    nextY = (event.clientY / window.innerHeight - 0.5) * -6;
    if (!frame) frame = requestAnimationFrame(apply);
  };

  const reset = () => {
    nextX = 0;
    nextY = 0;
    if (!frame) frame = requestAnimationFrame(apply);
  };

  window.addEventListener("pointermove", move, { passive: true });
  window.addEventListener("pointerleave", reset);
  window.addEventListener("blur", reset);
})();
