/* Small progressive-enhancement layer. No financial calculations here. */
(function () {
  'use strict';

  function ready(fn) {
    if (document.readyState !== 'loading') fn();
    else document.addEventListener('DOMContentLoaded', fn);
  }

  function resolveElement(value) {
    if (!value) return null;
    if (value.nodeType) return value;
    if (typeof value === 'string') {
      try { return document.querySelector(value); } catch (error) { return null; }
    }
    return null;
  }

  ready(function () {
    // Mobile navigation drawer: hidden drawers must not keep focusable links.
    var toggle = document.getElementById('nav-toggle');
    var sidebar = document.getElementById('portal-sidebar');
    var scrim = document.getElementById('nav-scrim');
    var mobileQuery = window.matchMedia ? window.matchMedia('(max-width: 767px)') : null;

    function isMobile() {
      return mobileQuery ? mobileQuery.matches : window.innerWidth < 768;
    }
    function setSidebarInteractive(open) {
      if (!sidebar) return;
      var inert = isMobile() && !open;
      if (inert) sidebar.setAttribute('inert', '');
      else sidebar.removeAttribute('inert');
      sidebar.inert = inert;
      if (inert) sidebar.setAttribute('aria-hidden', 'true');
      else sidebar.removeAttribute('aria-hidden');
    }
    function closeNav(restoreFocus) {
      if (!sidebar) return;
      var wasOpen = sidebar.classList.contains('sidebar-mobile-open');
      sidebar.classList.remove('sidebar-mobile-open');
      if (scrim) scrim.classList.add('hidden');
      document.body.classList.remove('nav-open');
      if (toggle) {
        toggle.setAttribute('aria-expanded', 'false');
        toggle.setAttribute('aria-label', 'Open navigation');
      }
      setSidebarInteractive(false);
      if (restoreFocus && wasOpen && toggle) toggle.focus();
    }
    setSidebarInteractive(false);

    if (toggle && sidebar) {
      toggle.addEventListener('click', function () {
        var open = !sidebar.classList.contains('sidebar-mobile-open');
        sidebar.classList.toggle('sidebar-mobile-open', open);
        if (scrim) scrim.classList.toggle('hidden', !open);
        document.body.classList.toggle('nav-open', open);
        toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
        toggle.setAttribute('aria-label', open ? 'Close navigation' : 'Open navigation');
        setSidebarInteractive(open);
        if (open) {
          var firstLink = sidebar.querySelector('a, button');
          if (firstLink) firstLink.focus();
        }
      });
    }
    if (scrim) scrim.addEventListener('click', function () { closeNav(true); });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') closeNav(true);
    });
    function handleViewportChange() { closeNav(false); }
    if (mobileQuery && mobileQuery.addEventListener) mobileQuery.addEventListener('change', handleViewportChange);
    else window.addEventListener('resize', handleViewportChange);

    // Account popover in the sidebar footer.
    var profileToggle = document.getElementById('profile-menu-toggle');
    var profileMenu = document.getElementById('profile-menu');
    function closeProfileMenu(restoreFocus) {
      if (!profileMenu || profileMenu.hidden) return;
      profileMenu.hidden = true;
      if (profileToggle) {
        profileToggle.setAttribute('aria-expanded', 'false');
        if (restoreFocus) profileToggle.focus();
      }
    }
    function openProfileMenu() {
      if (!profileMenu || !profileToggle) return;
      closeSidePanels(false);
      closeNav(false);
      profileMenu.hidden = false;
      profileToggle.setAttribute('aria-expanded', 'true');
      var firstItem = profileMenu.querySelector('a, button');
      if (firstItem) window.setTimeout(function () { firstItem.focus(); }, 20);
    }
    if (profileToggle && profileMenu) {
      profileToggle.addEventListener('click', function () {
        if (profileMenu.hidden) openProfileMenu();
        else closeProfileMenu(true);
      });
      profileMenu.addEventListener('click', function (event) {
        if (event.target.closest('a, button')) {
          window.setTimeout(function () { closeProfileMenu(false); }, 0);
        }
      });
    }

    // Side drawers (notifications) with Escape, outside-click and focus handling.
    var sideBackdrop = document.getElementById('side-panel-backdrop');
    var activePanel = null;
    var activePanelTrigger = null;
    function closeSidePanels(restoreFocus) {
      if (!activePanel) {
        if (sideBackdrop) sideBackdrop.hidden = true;
        return;
      }
      activePanel.hidden = true;
      if (sideBackdrop) sideBackdrop.hidden = true;
      if (activePanelTrigger) {
        activePanelTrigger.setAttribute('aria-expanded', 'false');
        if (restoreFocus) activePanelTrigger.focus();
      }
      activePanel = null;
      activePanelTrigger = null;
    }
    function openSidePanel(panel, trigger) {
      if (!panel) return;
      closeProfileMenu(false);
      closeSidePanels(false);
      closeNav(false);
      activePanel = panel;
      activePanelTrigger = trigger || null;
      panel.hidden = false;
      if (sideBackdrop) sideBackdrop.hidden = false;
      if (trigger) trigger.setAttribute('aria-expanded', 'true');
      var closeButton = panel.querySelector('[data-panel-close]');
      window.setTimeout(function () {
        if (closeButton) closeButton.focus();
        else panel.focus();
      }, 30);
    }
    document.querySelectorAll('[data-panel-toggle]').forEach(function (button) {
      button.addEventListener('click', function () {
        var panel = document.getElementById(button.getAttribute('data-panel-toggle') || '');
        if (!panel) return;
        if (activePanel === panel) closeSidePanels(true);
        else openSidePanel(panel, button);
      });
    });
    document.querySelectorAll('[data-panel-close]').forEach(function (closer) {
      closer.addEventListener('click', function () { closeSidePanels(true); });
    });
    document.addEventListener('click', function (event) {
      if (profileMenu && !profileMenu.hidden
          && !profileMenu.contains(event.target)
          && !profileToggle.contains(event.target)) {
        closeProfileMenu(false);
      }
      if (activePanel && !activePanel.contains(event.target)
          && !event.target.closest('[data-panel-toggle]')) {
        closeSidePanels(false);
      }
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') {
        if (activePanel) { closeSidePanels(true); return; }
        if (profileMenu && !profileMenu.hidden) { closeProfileMenu(true); return; }
      }
      if (event.key === 'Tab' && activePanel) {
        var focusable = activePanel.querySelectorAll(
          'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled])'
        );
        if (!focusable.length) return;
        var first = focusable[0];
        var last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    });

    // Focused edit dialogs. Native <dialog> gives Escape handling and focus
    // containment; the page behind keeps its scroll position instead of
    // jumping to the top when a query-param form is opened.
    var scrollKey = 'cb-elite:scroll-y';
    var confirmDialog = document.getElementById('app-confirm-dialog');
    var pendingConfirmControl = null;
    var scrollLock = { count: 0, y: 0, paddingRight: '' };

    function rememberScroll() {
      var y = scrollLock.count ? scrollLock.y : window.scrollY;
      try { sessionStorage.setItem(scrollKey, String(y)); } catch (error) { /* private mode */ }
    }

    function lockBodyScroll() {
      if (scrollLock.count === 0) {
        scrollLock.y = window.scrollY;
        scrollLock.paddingRight = document.body.style.paddingRight;
        var scrollbar = window.innerWidth - document.documentElement.clientWidth;
        document.body.style.position = 'fixed';
        document.body.style.top = '-' + scrollLock.y + 'px';
        document.body.style.left = '0';
        document.body.style.right = '0';
        document.body.style.width = '100%';
        if (scrollbar > 0) document.body.style.paddingRight = scrollbar + 'px';
      }
      scrollLock.count += 1;
    }

    function unlockBodyScroll() {
      scrollLock.count = Math.max(0, scrollLock.count - 1);
      if (scrollLock.count > 0) return;
      var y = scrollLock.y;
      document.body.style.position = '';
      document.body.style.top = '';
      document.body.style.left = '';
      document.body.style.right = '';
      document.body.style.width = '';
      document.body.style.paddingRight = scrollLock.paddingRight;
      window.scrollTo(0, y);
    }

    function openDialog(dialog) {
      if (!dialog || dialog.open) return;
      lockBodyScroll();
      if (typeof dialog.showModal === 'function') dialog.showModal();
      else dialog.setAttribute('open', '');
      var errorField = null;
      var error = dialog.querySelector('.field-error');
      if (error) {
        var wrapper = error.closest('.min-w-0') || error.parentElement;
        if (wrapper) errorField = wrapper.querySelector('input:not([type="hidden"]):not([disabled]), select:not([disabled]), textarea:not([disabled])');
      }
      var target = errorField
        || dialog.querySelector('[data-dialog-autofocus]')
        || dialog.querySelector('input:not([type="hidden"]):not([disabled]), select:not([disabled]), textarea:not([disabled])')
        || dialog.querySelector('button:not([disabled])');
      if (target) window.setTimeout(function () {
        target.focus();
        if (errorField && errorField.scrollIntoView) errorField.scrollIntoView({ block: 'center', inline: 'nearest' });
      }, 30);
    }

    function closeDialog(dialog) {
      if (!dialog || !dialog.open) return;
      if (typeof dialog.close === 'function') dialog.close();
      else dialog.removeAttribute('open');
    }

    document.querySelectorAll('[data-modal-link]').forEach(function (link) {
      link.addEventListener('click', rememberScroll);
    });

    var autoOpenDialogs = document.querySelectorAll('dialog[data-auto-open]');
    autoOpenDialogs.forEach(function (dialog) {
      var saved = Number(sessionStorage.getItem(scrollKey));
      if (saved) window.scrollTo(0, saved);
      openDialog(dialog);
      try { sessionStorage.removeItem(scrollKey); } catch (error) { /* ignore */ }
    });

    // Explicit dialog triggers (for example the contact-row quick actions menu).
    document.querySelectorAll('[data-open-dialog]').forEach(function (trigger) {
      trigger.addEventListener('click', function (event) {
        var dialog = document.getElementById(trigger.getAttribute('data-open-dialog'));
        if (!dialog) return;
        event.preventDefault();
        event.stopPropagation();
        openDialog(dialog);
      });
    });
    if (!autoOpenDialogs.length) {
      try { sessionStorage.removeItem(scrollKey); } catch (error) { /* ignore */ }
    }

    document.querySelectorAll('dialog').forEach(function (dialog) {
      dialog.addEventListener('click', function (event) {
        if (event.target === dialog) closeDialog(dialog);
      });
      dialog.addEventListener('close', function () {
        unlockBodyScroll();
        var closeUrl = dialog.getAttribute('data-dialog-close-url');
        if (closeUrl) {
          try { window.history.replaceState({}, '', closeUrl); } catch (error) { /* ignore */ }
        }
        var hasForm = dialog.querySelector('form');
        if (hasForm) {
          dialog.querySelectorAll('form').forEach(function (form) {
            form.reset();
            form.querySelectorAll('[data-submit-button]').forEach(function (button) {
              button.disabled = false;
              button.removeAttribute('aria-busy');
            });
          });
          if (window.AppUI && window.AppUI.clearUnsaved) window.AppUI.clearUnsaved();
        }
      });
    });

    document.addEventListener('click', function (event) {
      var closer = event.target.closest('[data-dialog-close]');
      if (!closer) return;
      var dialog = closer.closest('dialog');
      if (!dialog) return;
      event.preventDefault();
      closeDialog(dialog);
    });

    // A dialog form that fails validation re-renders the page. Keep the
    // position it was opened from so closing the re-opened dialog is not a
    // second jump to the top.
    document.querySelectorAll('dialog form').forEach(function (form) {
      form.addEventListener('submit', rememberScroll);
    });

    // Destructive actions use an in-app confirmation instead of window.confirm.
    document.addEventListener('click', function (event) {
      var control = event.target.closest('[data-confirm]');
      if (!control || !confirmDialog) return;
      if (control.dataset.confirmBypass === '1') {
        delete control.dataset.confirmBypass;
        return;
      }
      event.preventDefault();
      pendingConfirmControl = control;
      var title = confirmDialog.querySelector('[data-confirm-title]');
      var message = confirmDialog.querySelector('[data-confirm-message]');
      var label = confirmDialog.querySelector('[data-confirm-label]');
      if (title) title.textContent = control.getAttribute('data-confirm-title') || 'Confirm action';
      if (message) message.textContent = control.getAttribute('data-confirm') || 'Continue with this action?';
      if (label) {
        var actionLabel = control.getAttribute('data-confirm-label');
        if (!actionLabel) {
          var textOnly = control.cloneNode(true);
          textOnly.querySelectorAll('.material-symbols-outlined').forEach(function (icon) {
            icon.remove();
          });
          actionLabel = textOnly.textContent.trim().replace(/\s+/g, ' ');
        }
        label.textContent = actionLabel && actionLabel.length <= 28 ? actionLabel : 'Confirm';
      }
      openDialog(confirmDialog);
    });

    if (confirmDialog) {
      confirmDialog.querySelectorAll('[data-confirm-cancel]').forEach(function (button) {
        button.addEventListener('click', function () {
          pendingConfirmControl = null;
          closeDialog(confirmDialog);
        });
      });
      var acceptConfirm = confirmDialog.querySelector('[data-confirm-accept]');
      if (acceptConfirm) {
        acceptConfirm.addEventListener('click', function () {
          var control = pendingConfirmControl;
          pendingConfirmControl = null;
          closeDialog(confirmDialog);
          if (!control) return;
          control.dataset.confirmBypass = '1';
          control.click();
        });
      }
    }

    // Menus built from <details> close when the next click lands elsewhere.
    var menuDetails = document.querySelectorAll('details[data-close-on-outside]');
    document.addEventListener('click', function (event) {
      menuDetails.forEach(function (details) {
        if (details.open && !details.contains(event.target)) details.open = false;
      });
    });
    document.addEventListener('keydown', function (event) {
      if (event.key !== 'Escape') return;
      menuDetails.forEach(function (details) { details.open = false; });
    });

    // Keep the selected file-detail tab visible in the horizontally scrolling tab bar.
    // Server-rendered bottom-right notifications auto-dismiss and can be closed.
    document.querySelectorAll('[data-toast]').forEach(function (item) {
      var timer = window.setTimeout(function () {
        if (item.parentElement) item.parentElement.removeChild(item);
      }, 8000);
      var close = item.querySelector('[data-toast-close]');
      if (close) close.addEventListener('click', function () {
        window.clearTimeout(timer);
        if (item.parentElement) item.parentElement.removeChild(item);
      });
    });

    var activeTab = document.querySelector('.tabs .tab-active');
    if (activeTab) {
      window.setTimeout(function () {
        activeTab.scrollIntoView({ inline: 'center', block: 'nearest' });
      }, 40);
    }

    // A subtle shadow separates the sticky header from scrolling content.
    var appHeader = document.querySelector('header.sticky');
    if (appHeader) {
      var syncHeaderShadow = function () {
        appHeader.classList.toggle('shadow-card', window.scrollY > 4);
      };
      window.addEventListener('scroll', syncHeaderShadow, { passive: true });
      syncHeaderShadow();
    }

    // Copy small identifiers, with a clear success message.
    document.querySelectorAll('[data-copy]').forEach(function (button) {
      button.addEventListener('click', function () {
        var value = button.getAttribute('data-copy') || '';
        var done = function () { showToast('Copied ' + value, 'success'); };
        if (navigator.clipboard && window.isSecureContext) {
          navigator.clipboard.writeText(value).then(done).catch(function () {});
        } else {
          var helper = document.createElement('textarea');
          helper.value = value;
          helper.setAttribute('readonly', '');
          helper.style.position = 'fixed';
          helper.style.opacity = '0';
          document.body.appendChild(helper);
          helper.select();
          try { document.execCommand('copy'); done(); } catch (error) { /* ignore */ }
          document.body.removeChild(helper);
        }
      });
    });

    // Password show/hide
    document.querySelectorAll('[data-password-toggle]').forEach(function (button) {
      var input = button.parentElement.querySelector('input[type="password"], input[type="text"]');
      if (input) button.setAttribute('aria-pressed', input.type === 'text' ? 'true' : 'false');
      button.addEventListener('click', function () {
        if (!input) return;
        var showing = input.type === 'text';
        input.type = showing ? 'password' : 'text';
        button.textContent = showing ? 'Show' : 'Hide';
        button.setAttribute('aria-label', showing ? 'Show password' : 'Hide password');
        button.setAttribute('aria-pressed', showing ? 'false' : 'true');
        input.focus();
      });
    });

    // Whole-row/card navigation: open the row target unless the click landed on
    // a link, form control or another interactive element. Rows are focusable,
    // so Enter or Space opens the same target from the keyboard.
    document.querySelectorAll('[data-row-href]').forEach(function (row) {
      function openRow() {
        window.location.href = row.getAttribute('data-row-href');
      }
      row.addEventListener('click', function (event) {
        if (event.defaultPrevented || event.button !== 0) return;
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        if (event.target.closest('a, button, input, select, textarea, label, form, [data-no-row-link]')) return;
        openRow();
      });
      row.addEventListener('keydown', function (event) {
        if (event.key !== 'Enter' && event.key !== ' ' && event.key !== 'Spacebar') return;
        if (event.target !== row) return;
        event.preventDefault();
        openRow();
      });
    });

    // Hidden sections disable their controls so stale values are not submitted.
    function setControlsDisabled(scope, disabled) {
      scope.querySelectorAll('input, select, textarea').forEach(function (control) {
        if (control.type === 'hidden') return;
        if (disabled) control.setAttribute('disabled', 'disabled');
        else control.removeAttribute('disabled');
      });
    }

    var repRadios = document.querySelectorAll('input[name="representation"]');
    var conditionalSections = document.querySelectorAll('[data-conditional-section]');
    var dualRadios = document.querySelectorAll('input[name="dual_agent_mode"]');
    var agentSingleSections = document.querySelectorAll('[data-agent-single]');
    var agentPairSections = document.querySelectorAll('[data-agent-pair]');

    function currentRepresentation() {
      var selected = document.querySelector('input[name="representation"]:checked');
      return selected ? selected.value : 'buyer';
    }

    function currentDualMode() {
      var selected = document.querySelector('input[name="dual_agent_mode"]:checked');
      return selected ? selected.value : 'same';
    }

    function syncDualMode() {
      var splitSides = currentRepresentation() === 'dual' && currentDualMode() === 'different';
      agentSingleSections.forEach(function (section) {
        section.hidden = splitSides;
        setControlsDisabled(section, section.hidden);
      });
      agentPairSections.forEach(function (section) {
        section.hidden = !splitSides;
        setControlsDisabled(section, section.hidden);
      });
    }

    function syncRepresentation() {
      var rep = currentRepresentation();
      conditionalSections.forEach(function (section) {
        var showFor = (section.dataset.rep || '').split(',');
        section.hidden = !(showFor.indexOf(rep) !== -1 || showFor.indexOf('both') !== -1);
        setControlsDisabled(section, section.hidden);
      });
      syncDualMode();
    }
    if (repRadios.length) {
      repRadios.forEach(function (radio) { radio.addEventListener('change', syncRepresentation); });
      syncRepresentation();
    }
    if (dualRadios.length) {
      dualRadios.forEach(function (radio) { radio.addEventListener('change', syncDualMode); });
      syncDualMode();
    }

    var planRadios = document.querySelectorAll('input[name="plan"]');
    var planSections = document.querySelectorAll('[data-plan-fields]');
    function syncPlan() {
      var selected = document.querySelector('input[name="plan"]:checked');
      var plan = selected ? selected.value : 'split';
      planSections.forEach(function (section) {
        section.hidden = section.dataset.planFields !== plan;
        setControlsDisabled(section, section.hidden);
      });
    }
    if (planRadios.length) {
      planRadios.forEach(function (radio) { radio.addEventListener('change', syncPlan); });
      syncPlan();
    }

    var ariaId = 0;
    function nextId(prefix) {
      ariaId += 1;
      return prefix + '-' + ariaId;
    }
    function prepareTypeahead(input, menu) {
      if (!input || !menu) return;
      if (!input.id) input.id = nextId('typeahead-input');
      if (!menu.id) menu.id = input.id + '-menu';
      input.setAttribute('role', 'combobox');
      input.setAttribute('aria-autocomplete', 'list');
      input.setAttribute('aria-controls', menu.id);
      input.setAttribute('aria-expanded', 'false');
      menu.setAttribute('role', 'listbox');
    }
    function setTypeaheadOpen(input, menu, open) {
      if (!input || !menu) return;
      input.setAttribute('aria-expanded', open ? 'true' : 'false');
    }
    function setActiveOption(input, menu, nodes, index) {
      nodes.forEach(function (node, i) {
        node.setAttribute('aria-selected', i === index ? 'true' : 'false');
      });
      if (nodes[index] && input) input.setAttribute('aria-activedescendant', nodes[index].id);
      else if (input) input.removeAttribute('aria-activedescendant');
    }
    function clearActiveOption(input) {
      if (input) input.removeAttribute('aria-activedescendant');
    }

    // Searchable agent dropdown: show a visible, filtered menu and keep the
    // real select in sync. Native option[hidden] is unreliable in Chrome.
    document.querySelectorAll('[data-combo-search]').forEach(function (input) {
      var target = document.getElementById(input.dataset.target);
      if (!target) return;
      var wrapper = input.closest('[data-typeahead]');
      var menu = wrapper ? wrapper.querySelector('[data-typeahead-menu]') : null;
      prepareTypeahead(input, menu);
      var options = Array.prototype.slice.call(target.options).filter(function (option) {
        return !!option.value;
      }).map(function (option) {
        return { value: option.value, label: option.textContent.trim() };
      });
      var clearButtons = document.querySelectorAll('[data-combo-clear="' + input.id + '"]');
      var items = [];
      var activeIndex = -1;

      function syncClear() {
        clearButtons.forEach(function (button) {
          button.classList.toggle('hidden', !input.value);
        });
      }
      function close() {
        if (!menu) return;
        menu.classList.add('hidden');
        menu.innerHTML = '';
        items = [];
        activeIndex = -1;
        clearActiveOption(input);
        setTypeaheadOpen(input, menu, false);
      }
      function setActive(index) {
        if (!menu || !items.length) return;
        var nodes = menu.querySelectorAll('[data-typeahead-option]');
        if (!nodes.length) return;
        activeIndex = Math.max(0, Math.min(index, nodes.length - 1));
        nodes.forEach(function (node, i) {
          node.classList.toggle('bg-accent-soft', i === activeIndex);
        });
        setActiveOption(input, menu, nodes, activeIndex);
      }
      function choose(option) {
        input.value = option.label;
        target.value = option.value;
        close();
        syncClear();
        input.focus();
      }
      function render() {
        if (!menu) return;
        var term = input.value.toLowerCase().trim();
        items = options.filter(function (option) {
          return option.label.toLowerCase().indexOf(term) !== -1;
        });
        menu.innerHTML = '';
        activeIndex = -1;
        clearActiveOption(input);
        if (!items.length) {
          var empty = document.createElement('div');
          empty.className = 'typeahead-empty';
          empty.textContent = 'No agents match';
          menu.appendChild(empty);
          menu.classList.remove('hidden');
          setTypeaheadOpen(input, menu, true);
          return;
        }
        items.forEach(function (option, index) {
          var button = document.createElement('button');
          button.type = 'button';
          button.className = 'typeahead-item';
          button.id = menu.id + '-option-' + index;
          button.setAttribute('role', 'option');
          button.setAttribute('aria-selected', 'false');
          button.setAttribute('data-typeahead-option', String(index));
          button.textContent = option.label;
          button.addEventListener('mousedown', function (event) {
            event.preventDefault();
            choose(option);
          });
          menu.appendChild(button);
        });
        menu.classList.remove('hidden');
        setTypeaheadOpen(input, menu, true);
      }
      function sync() {
        var term = input.value.trim().toLowerCase();
        var selected = target.options[target.selectedIndex];
        if (selected && selected.value && selected.textContent.toLowerCase().indexOf(term) === -1) {
          target.value = '';
        }
        syncClear();
        render();
      }

      var initial = target.options[target.selectedIndex];
      if (initial && initial.value) input.value = initial.textContent.trim();

      input.addEventListener('input', sync);
      input.addEventListener('focus', render);
      input.addEventListener('keydown', function (event) {
        if (!menu || menu.classList.contains('hidden')) return;
        var nodes = menu.querySelectorAll('[data-typeahead-option]');
        if (event.key === 'ArrowDown') {
          event.preventDefault();
          setActive(activeIndex + 1);
        } else if (event.key === 'ArrowUp') {
          event.preventDefault();
          setActive(activeIndex - 1);
        } else if (event.key === 'Enter' && activeIndex >= 0 && nodes[activeIndex]) {
          event.preventDefault();
          choose(items[activeIndex]);
        } else if (event.key === 'Escape') {
          close();
        }
      });
      clearButtons.forEach(function (button) {
        button.addEventListener('click', function () {
          input.value = '';
          target.value = '';
          syncClear();
          render();
          input.focus();
        });
      });
      document.addEventListener('click', function (event) {
        if (wrapper && !wrapper.contains(event.target)) close();
      });
      syncClear();
      close();
    });

    // Shared live-suggestion helper. Rendering uses textContent so suggestions
    // from the server are never interpreted as HTML.
    function attachTypeahead(input, url, describe, onSelect) {
      var wrapper = input.closest('[data-typeahead]') || input.parentElement;
      var menu = wrapper ? wrapper.querySelector('[data-typeahead-menu]') : null;
      prepareTypeahead(input, menu);
      if (!menu) return;

      var timer = null;
      var controller = null;
      var items = [];
      var activeIndex = -1;

      function close() {
        menu.classList.add('hidden');
        menu.innerHTML = '';
        items = [];
        activeIndex = -1;
        clearActiveOption(input);
        setTypeaheadOpen(input, menu, false);
      }
      function setActive(index) {
        var nodes = menu.querySelectorAll('[data-typeahead-option]');
        if (!nodes.length) return;
        activeIndex = Math.max(0, Math.min(index, nodes.length - 1));
        nodes.forEach(function (node, i) {
          node.classList.toggle('bg-accent-soft', i === activeIndex);
        });
        setActiveOption(input, menu, nodes, activeIndex);
      }
      function fetchSuggestions() {
        var term = input.value.trim();
        if (term.length < 2) { close(); return; }
        if (controller) controller.abort();
        controller = new AbortController();
        fetch(url + '?q=' + encodeURIComponent(term), {
          signal: controller.signal,
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
        }).then(function (response) {
          if (!response.ok) throw new Error('Suggestion request failed');
          return response.json();
        }).then(function (data) {
          items = data.results || [];
          menu.innerHTML = '';
          activeIndex = -1;
          clearActiveOption(input);
          if (!items.length) {
            var empty = document.createElement('div');
            empty.className = 'typeahead-empty';
            empty.textContent = 'No matches';
            menu.appendChild(empty);
            menu.classList.remove('hidden');
            setTypeaheadOpen(input, menu, true);
            return;
          }
          items.forEach(function (item, index) {
            var button = document.createElement('button');
            button.type = 'button';
            button.className = 'typeahead-item';
            button.id = menu.id + '-option-' + index;
            button.setAttribute('role', 'option');
            button.setAttribute('aria-selected', 'false');
            button.setAttribute('data-typeahead-option', String(index));
            button.textContent = describe(item);
            button.addEventListener('mousedown', function (event) {
              event.preventDefault();
              onSelect(item);
              close();
            });
            menu.appendChild(button);
          });
          menu.classList.remove('hidden');
          setTypeaheadOpen(input, menu, true);
        }).catch(function (error) {
          if (error.name !== 'AbortError') close();
        });
      }

      input.addEventListener('input', function () {
        activeIndex = -1;
        clearActiveOption(input);
        clearTimeout(timer);
        timer = setTimeout(fetchSuggestions, 180);
      });
      input.addEventListener('keydown', function (event) {
        if (menu.classList.contains('hidden')) return;
        var nodes = menu.querySelectorAll('[data-typeahead-option]');
        if (event.key === 'ArrowDown') {
          event.preventDefault();
          setActive(activeIndex + 1);
        } else if (event.key === 'ArrowUp') {
          event.preventDefault();
          setActive(activeIndex - 1);
        } else if (event.key === 'Enter' && activeIndex >= 0 && nodes[activeIndex]) {
          event.preventDefault();
          nodes[activeIndex].click();
        } else if (event.key === 'Escape') {
          close();
        }
      });
      document.addEventListener('click', function (event) {
        if (wrapper && !wrapper.contains(event.target)) close();
      });
      close();
    }

    document.querySelectorAll('[data-file-suggest]').forEach(function (input) {
      var wrapper = input.closest('[data-typeahead]');
      var url = input.dataset.suggestUrl || (wrapper ? wrapper.getAttribute('data-suggest-url') : '');
      if (!url) return;
      attachTypeahead(input, url, function (item) {
        return item.file_number + ' — ' + item.address + ' (' + item.status + ')';
      }, function (item) {
        window.location.href = item.url;
      });
    });

    document.querySelectorAll('[data-address-suggest]').forEach(function (input) {
      var wrapper = input.closest('[data-typeahead]');
      var url = wrapper ? wrapper.getAttribute('data-suggest-url') : '';
      if (!url) return;
      attachTypeahead(input, url, function (item) {
        return item.address + (item.postal_code ? ' · ' + item.postal_code : '')
          + (item.city ? ', ' + item.city : '');
      }, function (item) {
        input.value = item.address;
        [['city', item.city], ['postal_code', item.postal_code],
         ['province', item.province], ['country', item.country]].forEach(function (pair) {
          var field = document.getElementById('id_' + pair[0]);
          if (field && pair[1]) field.value = pair[1];
        });
        var form = input.closest('form');
        if (form) form.dispatchEvent(new Event('input', { bubbles: true }));
      });
    });

    var roleSelect = document.querySelector('[data-contact-role-select]');
    var companyInput = document.querySelector('[data-company-field]');
    if (roleSelect && companyInput) {
      var companyWrapper = companyInput.closest('[data-contact-field="company"]');
      var detailsGrid = companyInput.closest('[data-contact-details-grid]');
      var firstNameWrapper = detailsGrid ? detailsGrid.querySelector('[data-contact-field="first_name"]') : null;
      var addressWrapper = detailsGrid ? detailsGrid.querySelector('[data-contact-field="address"]') : null;
      var companyLabel = companyWrapper ? companyWrapper.querySelector('label') : null;
      var brokerageHint = document.querySelector('[data-brokerage-hint]');

      function syncContactRole() {
        var opposite = roleSelect.value === 'opposite_brokerage';
        companyInput.required = opposite;
        if (companyLabel) companyLabel.textContent = opposite ? 'Brokerage Name' : 'Company';
        if (brokerageHint) brokerageHint.hidden = !opposite;
        if (!detailsGrid || !companyWrapper) return;
        if (opposite) {
          if (firstNameWrapper) detailsGrid.insertBefore(companyWrapper, firstNameWrapper);
          else detailsGrid.insertBefore(companyWrapper, detailsGrid.firstElementChild);
        } else if (addressWrapper) {
          detailsGrid.insertBefore(companyWrapper, addressWrapper);
        } else {
          detailsGrid.appendChild(companyWrapper);
        }
      }
      roleSelect.addEventListener('change', syncContactRole);
      syncContactRole();
    }

    var sourceSelects = document.querySelectorAll('[data-contact-source]');
    var detailFields = [
      'first_name', 'last_name', 'company', 'address', 'city', 'country',
      'province', 'postal_code', 'phone', 'mobile', 'email'
    ];
    sourceSelects.forEach(function (sourceSelect) {
      sourceSelect.addEventListener('change', function () {
        var option = sourceSelect.options[sourceSelect.selectedIndex];
        detailFields.forEach(function (field) {
          var input = document.getElementById('id_' + field);
          if (!input) return;
          var value = option ? option.getAttribute('data-' + field.replace(/_/g, '-')) : '';
          input.value = value || '';
        });
        var form = sourceSelect.closest('form');
        if (form) form.dispatchEvent(new Event('input', { bubbles: true }));
      });
    });

    // Search saved contacts and sync the selected result into the source select.
    document.querySelectorAll('[data-contact-picker]').forEach(function (wrapper) {
      var input = wrapper.querySelector('[data-contact-picker-input]');
      var results = wrapper.querySelector('[data-contact-picker-results]');
      var url = wrapper.getAttribute('data-picker-url');
      var source = document.querySelector('[data-contact-source]');
      if (!input || !results || !url || !source) return;
      var timer = null;
      var controller = null;
      function closeResults() {
        results.classList.add('hidden');
        results.innerHTML = '';
      }
      function fetchResults() {
        if (controller) controller.abort();
        controller = new AbortController();
        fetch(url + '?q=' + encodeURIComponent(input.value.trim()), {
          signal: controller.signal,
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
        }).then(function (response) {
          if (!response.ok) throw new Error('Contact search failed');
          return response.text();
        }).then(function (html) {
          results.innerHTML = html;
          results.classList.remove('hidden');
        }).catch(function (error) {
          if (error.name !== 'AbortError') closeResults();
        });
      }
      input.addEventListener('input', function () {
        clearTimeout(timer);
        timer = setTimeout(fetchResults, 200);
      });
      input.addEventListener('focus', function () {
        if (!results.innerHTML) fetchResults();
      });
      results.addEventListener('click', function (event) {
        var button = event.target.closest('[data-select-contact]');
        if (!button || !source) return;
        source.value = button.getAttribute('data-select-contact');
        source.dispatchEvent(new Event('change', { bubbles: true }));
        closeResults();
        var form = wrapper.closest('form');
        if (form) form.dispatchEvent(new Event('input', { bubbles: true }));
      });
      document.addEventListener('click', function (event) {
        if (!wrapper.contains(event.target)) closeResults();
      });
    });

    // Connect hints and field errors to their controls for assistive tech.
    document.querySelectorAll('.min-w-0').forEach(function (wrapper) {
      var control = wrapper.querySelector('input:not([type="hidden"]), select, textarea');
      if (!control) return;
      var describedBy = control.getAttribute('aria-describedby') || '';
      var ids = describedBy ? describedBy.split(/\s+/).filter(Boolean) : [];
      var hint = wrapper.querySelector('.field-hint');
      if (hint) {
        if (!hint.id) hint.id = (control.id || nextId('field')) + '-hint';
        if (ids.indexOf(hint.id) === -1) ids.push(hint.id);
      }
      var errors = wrapper.querySelectorAll('.field-error');
      errors.forEach(function (error, index) {
        if (!error.id) error.id = (control.id || nextId('field')) + '-error-' + (index + 1);
        if (ids.indexOf(error.id) === -1) ids.push(error.id);
      });
      if (errors.length) control.setAttribute('aria-invalid', 'true');
      else control.removeAttribute('aria-invalid');
      if (ids.length) control.setAttribute('aria-describedby', ids.join(' '));
    });

    // Unsaved-change tracking with one warning per page.
    var hasUnsavedChanges = false;
    function clearUnsavedChanges() {
      hasUnsavedChanges = false;
      var bar = document.querySelector('[data-unsaved-bar]');
      if (bar) bar.classList.remove('is-visible');
    }
    document.querySelectorAll('[data-dirty-form]').forEach(function (form) {
      var bar = document.querySelector('[data-unsaved-bar]');
      function markDirty() {
        hasUnsavedChanges = true;
        if (bar) bar.classList.add('is-visible');
      }
      function markIfOwnControl(event) {
        // Fields associated with a different form via the form="" attribute
        // (for example the monthly dues ledger) do not dirty this form.
        if (event.target.form && event.target.form !== form) return;
        markDirty();
      }
      form.addEventListener('input', markIfOwnControl);
      form.addEventListener('change', markIfOwnControl);
      form.addEventListener('submit', clearUnsavedChanges);
    });
    window.addEventListener('beforeunload', function (event) {
      if (!hasUnsavedChanges) return;
      event.preventDefault();
      event.returnValue = '';
    });

    // Submitting state that preserves leading icons and explicit label spans.
    document.querySelectorAll('[data-submit-button]').forEach(function (button) {
      var form = button.closest('form') || button.form;
      if (!form) return;
      var label = button.querySelector('[data-submit-label]');
      var originalLabel = label ? label.textContent : null;
      var originalTextNode = null;
      var originalText = null;
      if (!label) {
        originalTextNode = Array.prototype.find.call(button.childNodes, function (node) {
          return node.nodeType === 3 && node.textContent.trim();
        });
        if (originalTextNode) originalText = originalTextNode.textContent;
      }
      function restore() {
        button.disabled = false;
        button.removeAttribute('aria-busy');
        if (label && originalLabel !== null) label.textContent = originalLabel;
        else if (originalTextNode && originalText !== null) originalTextNode.textContent = originalText;
        else if (button.textContent === 'Saving…') button.textContent = originalLabel || '';
      }
      form.addEventListener('submit', function () {
        button.disabled = true;
        button.setAttribute('aria-busy', 'true');
        if (label) label.textContent = 'Saving…';
        else if (originalTextNode) originalTextNode.textContent = ' Saving…';
        else button.textContent = 'Saving…';
      });
      form.addEventListener('htmx:afterRequest', restore);
    });

    // HTMX request feedback: busy regions, inline preview errors and a toast.
    var toast = document.getElementById('htmx-toast');
    var toastMessage = toast ? toast.querySelector('[data-toast-message]') : null;
    var toastIcon = toast ? toast.querySelector('[data-toast-icon]') : null;
    var toastTimer = null;
    function showToast(message, kind) {
      if (!toast) return;
      var success = kind === 'success';
      toast.classList.toggle('border-red-200', !success);
      toast.classList.toggle('text-red-800', !success);
      toast.classList.toggle('border-emerald-200', success);
      toast.classList.toggle('text-emerald-800', success);
      toast.setAttribute('role', success ? 'status' : 'alert');
      if (toastIcon) toastIcon.textContent = success ? 'check_circle' : 'cloud_off';
      if (toastMessage) toastMessage.textContent = message;
      toast.hidden = false;
      clearTimeout(toastTimer);
      toastTimer = setTimeout(function () { toast.hidden = true; }, 4000);
    }
    function hideToast() {
      if (!toast) return;
      clearTimeout(toastTimer);
      toast.hidden = true;
    }
    function previewError() {
      return document.querySelector('[data-preview-error]');
    }
    function setBusy(target, busy) {
      if (!target || !target.setAttribute) return;
      if (target.id === 'results' || target.id === 'billing-preview') {
        target.setAttribute('aria-busy', busy ? 'true' : 'false');
      }
    }
    document.body.addEventListener('htmx:beforeRequest', function (event) {
      var target = resolveElement(event.detail && event.detail.target);
      setBusy(target, true);
      var errorBox = previewError();
      if (errorBox) errorBox.hidden = true;
    });
    document.body.addEventListener('htmx:afterRequest', function (event) {
      var target = resolveElement(event.detail && event.detail.target);
      setBusy(target, false);
      if (event.detail && event.detail.successful) {
        hideToast();
        var errorBox = previewError();
        if (errorBox) errorBox.hidden = true;
      }
    });
    ['htmx:responseError', 'htmx:sendError', 'htmx:timeout'].forEach(function (name) {
      document.body.addEventListener(name, function () {
        showToast('That update could not be completed. Please try again.');
        var errorBox = previewError();
        if (errorBox) errorBox.hidden = false;
      });
    });

    // Filter a native contact <select> by its visible option text (accessible
    // keyboard/mobile select remains the control that submits the chosen id).
    document.querySelectorAll('[data-contact-filter-input]').forEach(function (input) {
      var targetId = input.getAttribute('data-contact-filter-input');
      var select = document.getElementById(targetId);
      if (!select) return;
      var picker = input.closest('[data-primary-contact-picker]') || input.closest('form');
      var count = picker ? picker.querySelector('[data-contact-filter-count]') : null;
      var originalOptions = Array.prototype.slice.call(select.options).map(function (opt) {
        return opt.cloneNode(true);
      });
      function applyFilter() {
        var term = (input.value || '').trim().toLowerCase();
        var selectedValue = select.value;
        while (select.options.length) select.remove(0);
        var visible = 0;
        originalOptions.forEach(function (opt) {
          var matches = !term || (opt.textContent || '').toLowerCase().indexOf(term) !== -1;
          if (matches || opt.value === selectedValue) {
            select.add(opt.cloneNode(true));
            visible += 1;
          }
        });
        select.value = selectedValue;
        if (count) {
          count.textContent = visible + ' contact option' + (visible === 1 ? '' : 's') + ' shown' + (term ? ' for “' + input.value + '”' : '');
        }
      }
      var clear = picker ? picker.querySelector('[data-contact-filter-clear]') : null;
      if (clear) {
        clear.addEventListener('click', function () {
          input.value = '';
          select.value = '';
          applyFilter();
          select.focus();
        });
      }
      input.addEventListener('input', applyFilter);
      applyFilter();
    });

    // Notes reveal on hover/focus (CSS) and click/tap toggle (JS).
    document.querySelectorAll('[data-note-reveal]').forEach(function (wrapper) {
      var button = wrapper.querySelector('[data-note-reveal-btn]');
      if (!button) return;
      button.addEventListener('click', function (event) {
        event.preventDefault();
        event.stopPropagation();
        var open = wrapper.getAttribute('data-open') === 'true';
        wrapper.setAttribute('data-open', open ? 'false' : 'true');
        button.setAttribute('aria-expanded', open ? 'false' : 'true');
      });
    });

    window.AppUI = {
      toast: showToast,
      openDialog: openDialog,
      closeDialog: closeDialog,
      clearUnsaved: clearUnsavedChanges,
    };
  });
})();
