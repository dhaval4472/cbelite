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
    document.addEventListener('click', function (event) {
      var field = event.target;
      if (field.matches('input[type="date"]:enabled:not([readonly])') && field.showPicker) {
        try { field.showPicker(); } catch (error) { /* Native control remains usable. */ }
      }
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Backspace' && event.target.matches('input[type="date"]:enabled:not([readonly])')) {
        event.preventDefault();
        event.target.value = '';
        event.target.dispatchEvent(new Event('input', {bubbles: true}));
        event.target.dispatchEvent(new Event('change', {bubbles: true}));
      }
    });
    document.querySelectorAll('[name="same_date"]').forEach(function (box) {
      const fields = box.form.elements;
      function sync() {
        fields.acceptance_date.readOnly = box.checked;
        if (box.checked) fields.acceptance_date.value = fields.offer_date.value;
      }
      box.addEventListener('change', sync);
      fields.offer_date.addEventListener('input', sync);
      sync();
    });
    document.querySelectorAll('[data-professional]').forEach(function (group) {
      const company = group.querySelector('[name$="-outside_company"]');
      const agent = group.querySelector('[name$="-outside_agent"]');
      function fill(field, other, key) {
        const matches = Array.from(field.list.options).filter(option =>
          option.value.trim().toLowerCase() === field.value.trim().toLowerCase());
        if (matches.length === 1) other.value = matches[0].dataset[key].trim();
      }
      let saved = [company.value, agent.value].join('\n');
      let saving = false;
      const state = group.querySelector('[data-contact-state]');
      async function saveContact() {
        const current = [company.value, agent.value].join('\n');
        if (saving || current === saved || !company.value.trim()) return;
        const data = new FormData();
        data.set('csrfmiddlewaretoken', company.form.elements.csrfmiddlewaretoken.value);
        data.set('contact_side', group.dataset.professional);
        data.set(company.name, company.value);
        data.set(agent.name, agent.value);
        saving = true;
        state.textContent = 'Saving contact…';
        try {
          const response = await fetch(group.dataset.contactUrl, {method: 'POST', body: data});
          const result = await response.json();
          if (!response.ok || !result.id) throw new Error();
          saved = current;
          state.textContent = 'Contact saved';
        } catch (error) {
          state.textContent = 'Contact not saved. Check the name and brokerage and try again.';
        } finally {
          saving = false;
          if (saved === current && !group.contains(document.activeElement)) saveContact();
        }
      }
      group.addEventListener('focusout', function (event) {
        if (!group.contains(event.relatedTarget)) saveContact();
      });
      let suggestedAgent = '';
      company.addEventListener('input', function () {
        // The office may be correcting a selected agent's brokerage.
        if (agent.value && agent.value !== suggestedAgent) return;
        fill(company, agent, 'agent');
        suggestedAgent = agent.value;
      });
      agent.addEventListener('input', function () {
        suggestedAgent = '';
        fill(agent, company, 'company');
      });
    });
    document.querySelectorAll('[data-issue-date]').forEach(function (wrap) {
      const fields = wrap.closest('form').elements;
      function update() {
        const cheque = fields.method.value === 'cheque';
        wrap.hidden = !cheque;
        fields.cheque_date.disabled = !cheque;
        fields.cheque_date.required = cheque;
        fields.date_cleared.required = !cheque;
      }
      fields.method.addEventListener('change', update);
      update();
    });
    document.querySelectorAll('[data-condition-refund]').forEach(function (button) {
      button.addEventListener('click', () => { button.form.elements.notes.value = 'Condition not satisfied'; });
    });
    document.querySelectorAll('select[name^="refund_of_"]').forEach(function (select) {
      select.addEventListener('change', function () {
        const fields = select.form.elements;
        const source = select.selectedOptions[0];
        if (!source || !source.value) return;
        fields.paid_to.value = source.dataset.payer || '';
        fields.amount.value = source.dataset.remaining || '';
        fields.refund_recipient_type.value = 'original_depositor';
      });
    });
    document.querySelectorAll('form input[name="date_deposited"]').forEach(function (deposit) {
      const receipt = deposit.form.elements.date_received;
      if (!receipt) return;
      const warning = document.createElement('p');
      warning.className = 'text-xs font-semibold text-amber-800 mt-2';
      warning.setAttribute('role', 'status');
      deposit.after(warning);
      function checkGap() {
        warning.textContent = deposit.valueAsNumber - receipt.valueAsNumber > 86400000
          ? 'More than one day after receipt. Check the deposit date and reason for the delay.' : '';
      }
      receipt.addEventListener('input', checkGap);
      deposit.addEventListener('input', checkGap);
      checkGap();
    });
    document.querySelectorAll('[data-trust-cheque]').forEach(function (panel) {
      const form = panel.closest('form');
      const method = form.elements.namedItem('method');
      const button = panel.querySelector('button');
      const error = panel.querySelector('[role="alert"]');
      function updateCheque() {
        panel.hidden = method.value !== 'cheque';
        error.hidden = true;
      }
      method.addEventListener('change', updateCheque);
      updateCheque();
      // Use a separate endpoint. Never submit the payment form when printing.
      button.addEventListener('click', async function () {
        if (method.value !== 'cheque') return;
        const preview = window.open('about:blank', '_blank');
        if (!preview) {
          error.textContent = 'Allow pop-ups for this site to open the cheque PDF.';
          error.hidden = false;
          return;
        }
        preview.opener = null;
        button.disabled = true;
        error.hidden = true;
        try {
          const data = new FormData(form);
          if (!['deposit_refund', 'trust_return'].includes(data.get('payment_type'))) data.delete('scan');
          const response = await fetch(button.dataset.chequeUrl, {method: 'POST', body: data});
          const type = response.headers.get('Content-Type') || '';
          if (!response.ok || !type.includes('application/pdf')) {
            const result = type.includes('application/json') ? await response.json() : {};
            preview.close();
            error.textContent = result.error || 'Unable to open the sample. Refresh the Trust tab and try again.';
            error.hidden = false;
            const field = form.elements.namedItem(result.field);
            if (field && field.focus) field.focus();
            return;
          }
          const url = URL.createObjectURL(await response.blob());
          preview.location.replace(url);
          window.setTimeout(function () { URL.revokeObjectURL(url); }, 60000);
        } catch (failure) {
          preview.close();
          error.textContent = 'Unable to open the cheque PDF. Please try again.';
          error.hidden = false;
        } finally {
          button.disabled = false;
        }
      });
    });

    const selection = document.querySelector('[data-payload-selection]');
    if (selection && selection.querySelector('[data-select-all]')) {
      const all = selection.querySelector('[data-select-all]');
      const files = Array.from(selection.querySelectorAll('input[name="files"]'));
      const send = selection.querySelector('button[type="submit"]');
      selection.querySelector('[data-select-label]').hidden = false;
      function updateSelection() {
        const count = files.filter(file => file.checked).length;
        all.disabled = !files.length;
        all.checked = count > 0 && count === files.length;
        all.indeterminate = count > 0 && count < files.length;
        send.disabled = !count;
        send.textContent = count ? 'Send to Payload (' + count + ')' : 'Send to Payload';
      }
      selection.addEventListener('change', event => {
        if (event.target === all) files.forEach(file => { file.checked = all.checked; });
        updateSelection();
      });
      window.addEventListener('pageshow', updateSelection);
      updateSelection();
    }

    // Touch devices cannot hover reliably, so keep filename actions visible.
    if ((navigator.maxTouchPoints || 0) > 0
        && window.matchMedia && window.matchMedia('(pointer: coarse)').matches) {
      document.documentElement.classList.add('touch-ui');
    }
    document.addEventListener('touchstart', function () {
      document.documentElement.classList.add('touch-ui');
    }, { once: true, passive: true });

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

    function firstError(root) {
      var field = root.querySelector(':is(input, select, textarea)[aria-invalid="true"]:not([disabled]):not([type="hidden"])');
      var target = field || root.querySelector('.field-error:not([hidden])');
      if (!target) return null;
      if (!field) target.tabIndex = -1;
      for (var parent = target.parentElement; parent; parent = parent.parentElement) {
        if (parent.tagName === 'DETAILS') parent.open = true;
      }
      return target;
    }

    function focusError(root) {
      var target = firstError(root);
      if (!target) return;
      target.focus();
      target.scrollIntoView({block: 'center', inline: 'nearest'});
    }

    function openDialog(dialog) {
      if (!dialog || dialog.open) return;
      lockBodyScroll();
      if (typeof dialog.showModal === 'function') dialog.showModal();
      else dialog.setAttribute('open', '');
      var errorField = firstError(dialog);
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

    document.querySelectorAll('[data-edit-commission]').forEach(function (row) {
      row.addEventListener('dblclick', function () {
        openDialog(document.getElementById(row.dataset.editCommission));
      });
    });

    // The ledger can be replaced by HTMX. Fetch private evidence only on intent.
    var proofTimer, proofPanel, proofLink, proofUrl;
    function hideProof() {
      clearTimeout(proofTimer);
      if (proofPanel) proofPanel.remove();
      if (proofUrl) URL.revokeObjectURL(proofUrl);
      proofPanel = proofUrl = proofLink = null;
    }
    function showProof(event) {
      var link = event.target.closest && event.target.closest('[data-proof-preview]');
      if (!link || link === proofLink || event.pointerType === 'touch') return;
      hideProof();
      proofLink = link;
      proofTimer = setTimeout(async function () {
        try {
          var result = await fetch(link.href, { mode: 'same-origin', cache: 'no-store' });
          if (!result.ok || result.redirected || link !== proofLink) return;
          var blob = await result.blob();
          if (link !== proofLink || !link.isConnected ||
              !['image/png', 'image/jpeg', 'application/pdf'].includes(blob.type)) return;
          var pdf = blob.type === 'application/pdf';
          var panel = document.createElement(pdf ? 'iframe' : 'img');
          panel.className = 'proof-preview';
          panel.title = 'Supporting document preview';
          panel.setAttribute('aria-hidden', 'true');
          panel.tabIndex = -1;
          proofUrl = URL.createObjectURL(blob);
          panel.src = proofUrl + (pdf ? '#toolbar=0&view=Fit' : '');
          document.body.appendChild(panel);
          proofPanel = panel;
          var bounds = link.getBoundingClientRect();
          panel.style.left = Math.max(8, Math.min(bounds.left, innerWidth - panel.offsetWidth - 8)) + 'px';
          panel.style.top = (bounds.top > innerHeight / 2
            ? bounds.top - panel.offsetHeight - 8 : bounds.bottom + 8) + 'px';
        } catch (_) { if (link === proofLink) hideProof(); }
      }, 280);
    }
    ['pointerover', 'focusin'].forEach(function (name) { document.addEventListener(name, showProof); });
    ['pointerout', 'focusout'].forEach(function (name) {
      document.addEventListener(name, function (event) { if (event.target === proofLink) hideProof(); });
    });
    document.addEventListener('keydown', function (event) { if (event.key === 'Escape') hideProof(); });
    document.addEventListener('scroll', function () {
      // Focus or keyboard navigation can scroll the link into view before its preview opens.
      if (proofPanel) hideProof();
    }, true);

    document.querySelectorAll('[data-payment-form]').forEach(function (form) {
      var label = form.closest('dialog').querySelector('[data-submit-label]');
      function updatePaymentMode() {
        var plan = form.elements.payout_date.value > form.dataset.today;
        var fields = form.querySelector('[data-confirm-payment]');
        form.elements.intent.value = plan ? 'plan' : 'record';
        fields.disabled = fields.hidden = plan;
        if (plan) form.elements.confirm.checked = false;
        label.textContent = plan ? 'Save planned date' : 'Confirm & record payout';
        form.querySelector('[data-plan-help]').textContent = plan
          ? 'Only the date will be saved. Confirm the payout separately after paying the agent.'
          : 'Choose a future date to plan payment.';
      }
      form.elements.payout_date.addEventListener('input', updatePaymentMode);
      updatePaymentMode();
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
        if (dialog.dataset.billingReturn) window.location.replace(dialog.dataset.billingReturn);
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
    // Query the open menus each time so HTMX-replaced results keep working.
    document.addEventListener('click', function (event) {
      document.querySelectorAll('details[data-close-on-outside][open]').forEach(function (details) {
        if (details.contains(event.target)) return;
        if (details.matches('[data-row-actions]')) closeRowActionMenu(details, false);
        else details.open = false;
      });
    });
    document.addEventListener('keydown', function (event) {
      if (event.key !== 'Escape') return;
      document.querySelectorAll('details[data-close-on-outside][open]').forEach(function (details) {
        var focusInside = details.contains(document.activeElement);
        if (details.matches('[data-row-actions]')) closeRowActionMenu(details, focusInside);
        else details.open = false;
      });
    });

    // Keep the selected file-detail tab visible in the horizontally scrolling tab bar.
    // Server-rendered bottom-right notifications: dedupe, readable timing and explicit dismissal.
    var seenToastText = {};
    document.querySelectorAll('[data-toast]').forEach(function (item) {
      var text = (item.textContent || '').replace(/\s+/g, ' ').trim();
      if (text && seenToastText[text]) {
        if (item.parentElement) item.parentElement.removeChild(item);
        return;
      }
      if (text) seenToastText[text] = true;
      var isError = item.classList.contains('toast-error');
      var timer = null;
      var isRemoving = false;
      function removeItem() {
        if (isRemoving) return;
        isRemoving = true;
        var reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        if (reduceMotion || !window.requestAnimationFrame) {
          if (item.parentElement) item.parentElement.removeChild(item);
          return;
        }
        item.classList.add('is-dismissing');
        window.setTimeout(function () {
          if (item.parentElement) item.parentElement.removeChild(item);
        }, 170);
      }
      function schedule() {
        if (isError) return;
        timer = window.setTimeout(removeItem, 15000);
      }
      schedule();
      item.addEventListener('mouseenter', function () { window.clearTimeout(timer); });
      item.addEventListener('mouseleave', schedule);
      item.addEventListener('focusin', function () { window.clearTimeout(timer); });
      item.addEventListener('focusout', schedule);
      var close = item.querySelector('[data-toast-close]');
      if (close) close.addEventListener('click', function () {
        window.clearTimeout(timer);
        removeItem();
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
        if (event.target.closest('a, button, input, select, textarea, label, form, details, summary, [data-no-row-link], [data-row-actions]')) return;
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

    var repControls = document.querySelectorAll('[name="representation"]');
    var conditionalSections = document.querySelectorAll('[data-conditional-section]');
    var dualControls = document.querySelectorAll('[name="dual_agent_mode"]');
    var agentSingleSections = document.querySelectorAll('[data-agent-single]');
    var agentPairSections = document.querySelectorAll('[data-agent-pair]');

    function currentRepresentation() {
      var radios = document.querySelectorAll('input[name="representation"]:checked');
      if (radios.length) return radios[0].value;
      var select = document.querySelector('select[name="representation"]');
      return select ? select.value : 'buyer';
    }

    function currentDualMode() {
      var radios = document.querySelectorAll('input[name="dual_agent_mode"]:checked');
      if (radios.length) return radios[0].value;
      var select = document.querySelector('select[name="dual_agent_mode"]');
      return select ? select.value : 'same';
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
    if (repControls.length) {
      repControls.forEach(function (control) { control.addEventListener('change', syncRepresentation); });
      syncRepresentation();
    }
    if (dualControls.length) {
      dualControls.forEach(function (control) { control.addEventListener('change', syncDualMode); });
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

      var tagsWrapper = wrapper ? wrapper.closest('[data-agent-field]') : null;
      var tagsContainer = tagsWrapper ? tagsWrapper.querySelector('[data-agent-tags]') : null;
      var searchWrap = tagsWrapper ? tagsWrapper.querySelector('[data-agent-search-wrap]') : null;
      var palette = ['agent-tag-1', 'agent-tag-2', 'agent-tag-3', 'agent-tag-4', 'agent-tag-5', 'agent-tag-6'];
      function renderAgentTag() {
        if (!tagsContainer) return;
        tagsContainer.innerHTML = '';
        var selected = target.options[target.selectedIndex];
        if (searchWrap) searchWrap.classList.toggle('hidden', !!(selected && selected.value));
        if (!selected || !selected.value) return;
        var label = selected.textContent.trim();
        var name = label.split(' — ')[0];
        var tag = document.createElement('span');
        tag.className = 'agent-tag agent-tag-1';
        tag.title = label;
        var text = document.createElement('span');
        text.textContent = name;
        tag.appendChild(text);
        var remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'agent-tag-remove';
        remove.setAttribute('aria-label', 'Remove ' + name);
        remove.textContent = '×';
        remove.addEventListener('click', function () {
          input.value = '';
          target.value = '';
          target.dispatchEvent(new Event('change', { bubbles: true }));
          syncClear();
          close();
          if (searchWrap) searchWrap.classList.remove('hidden');
          input.focus();
        });
        tag.appendChild(remove);
        tagsContainer.appendChild(tag);
      }
      function syncClear() {
        clearButtons.forEach(function (button) {
          button.classList.toggle('hidden', !input.value && !target.value);
        });
        renderAgentTag();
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
        target.dispatchEvent(new Event('change', { bubbles: true }));
      }
      function render() {
        if (!menu) return;
        var term = input.value.toLowerCase().trim();
        if (!term) { close(); return; }
        items = options.filter(function (option) {
          return option.label.toLowerCase().indexOf(term) !== -1
            || option.label.replace(/ — /g, ' ').toLowerCase().indexOf(term) !== -1;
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
      input.addEventListener('focus', function () { if (input.value.trim()) render(); });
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
          target.dispatchEvent(new Event('change', { bubbles: true }));
          syncClear();
          render();
          if (searchWrap) searchWrap.classList.remove('hidden');
          input.focus();
        });
      });
      document.addEventListener('click', function (event) {
        if (wrapper && !wrapper.contains(event.target)) close();
      });
      syncClear();
      close();
    });

    // Float the address list above clipped cards and dialogs. The visible
    // viewport also accounts for the on-screen keyboard on phones.
    function addressMenu(input, menu) {
      if (!menu.showPopover) return null;
      menu.setAttribute('popover', 'manual');
      var viewport = window.visualViewport || window;
      function position() {
        var rect = input.getBoundingClientRect();
        var top = viewport.offsetTop || 0;
        var bottom = top + (viewport.height || window.innerHeight);
        var above = rect.top - top - 10;
        var below = bottom - rect.bottom - 10;
        menu.style.width = rect.width + 'px';
        menu.style.left = rect.left + 'px';
        var up = below < Math.min(menu.scrollHeight + 2, 256) && above > below;
        menu.style.maxHeight = Math.max(0, Math.min(256, up ? above : below)) + 'px';
        menu.style.top = (up ? rect.top - menu.offsetHeight - 4 : rect.bottom + 4) + 'px';
      }
      return function (open) {
        if (open) {
          var rect = input.getBoundingClientRect();
          var top = viewport.offsetTop || 0;
          if (rect.top < top || rect.bottom > top + (viewport.height || window.innerHeight)) {
            input.scrollIntoView({ block: 'center', behavior: 'instant' });
          }
          menu.showPopover();
          position();
          window.addEventListener('scroll', position, true);
          viewport.addEventListener('resize', position);
          viewport.addEventListener('scroll', position);
        } else {
          if (menu.matches(':popover-open')) menu.hidePopover();
          window.removeEventListener('scroll', position, true);
          viewport.removeEventListener('resize', position);
          viewport.removeEventListener('scroll', position);
        }
      };
    }

    // Shared live-suggestion helper. Rendering uses textContent so suggestions
    // from the server are never interpreted as HTML.
    function attachTypeahead(input, url, describe, onSelect) {
      var wrapper = input.closest('[data-typeahead]') || input.parentElement;
      var menu = wrapper ? wrapper.querySelector('[data-typeahead-menu]') : null;
      prepareTypeahead(input, menu);
      if (!menu) return;

      var timer = null;
      var controller = null;
      var activeIndex = -1;
      var address = input.hasAttribute('data-address-suggest');
      var floatMenu = address && addressMenu(input, menu);
      var selectWhenReady = false;

      function close() {
        clearTimeout(timer);
        if (controller) controller.abort();
        controller = null;
        selectWhenReady = false;
        if (floatMenu) floatMenu(false);
        menu.classList.add('hidden');
        menu.innerHTML = '';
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
        nodes[activeIndex].scrollIntoView({ block: 'nearest' });
      }
      function fetchSuggestions() {
        timer = null;
        var term = input.value.trim();
        if (term.length < 3) { close(); return; }
        controller = new AbortController();
        var signal = controller.signal;
        fetch(url + '?q=' + encodeURIComponent(term), {
          signal: signal,
          headers: { 'X-Requested-With': 'XMLHttpRequest' },
        }).then(function (response) {
          if (!response.ok) throw new Error('Suggestion request failed');
          return response.json();
        }).then(function (data) {
          if (signal.aborted || input.value.trim() !== term) return;
          var items = data.results || [];
          if (selectWhenReady && items.length === 1 && !items[0].street_only) {
            onSelect(items[0]);
            close();
            return;
          }
          menu.innerHTML = '';
          activeIndex = -1;
          clearActiveOption(input);
          if (!items.length) {
            if (address) { close(); return; }
            var empty = document.createElement('div');
            empty.className = 'typeahead-empty';
            empty.textContent = 'No matching files.';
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
            button.tabIndex = -1;
            if (address) {
              var street = document.createElement('span');
              street.className = 'block font-medium';
              street.textContent = item.address;
              var location = document.createElement('span');
              location.className = 'block text-xs text-ink-3';
              location.textContent = describe(item);
              button.append(street, location);
            } else {
              button.textContent = describe(item);
            }
            button.addEventListener('mousedown', function (event) {
              event.preventDefault();
            });
            button.addEventListener('click', function () {
              onSelect(item);
              close();
            });
            menu.appendChild(button);
          });
          menu.classList.remove('hidden');
          if (floatMenu) floatMenu(true);
          setTypeaheadOpen(input, menu, true);
        }).catch(function (error) {
          if (!signal.aborted) close();
        });
      }

      input.addEventListener('address-prefilled', close);
      input.addEventListener('input', function () {
        close();
        if (input.value.trim().length >= 3) timer = setTimeout(fetchSuggestions, address ? 110 : 180);
      });
      if (address) {
        input.addEventListener('focus', function () {
          if (input.value.trim().length < 3) return;
          close();
          timer = setTimeout(fetchSuggestions, 110);
        });
        input.addEventListener('focusout', close);
      }
      input.addEventListener('keydown', function (event) {
        if (event.isComposing) return;
        var nodes = menu.querySelectorAll('[data-typeahead-option]');
        if (address && event.key === 'Enter') {
          // Enter in the address field must never submit a half-filled form.
          event.preventDefault();
          if (nodes.length) nodes[Math.max(0, activeIndex)].click();
          else if (timer || controller) {
            selectWhenReady = true;
            if (timer) {
              clearTimeout(timer);
              fetchSuggestions();
            }
          }
          return;
        }
        if (event.key === 'Tab' || event.key === 'Escape') {
          if (address && event.key === 'Tab' && nodes[activeIndex]) nodes[activeIndex].click();
          if (event.key === 'Escape' && !menu.classList.contains('hidden')) event.preventDefault();
          close();
          return;
        }
        if (menu.classList.contains('hidden')) return;
        if (event.key === 'ArrowDown') {
          event.preventDefault();
          setActive(activeIndex + 1);
        } else if (event.key === 'ArrowUp') {
          event.preventDefault();
          setActive(address && activeIndex < 0 ? nodes.length - 1 : activeIndex - 1);
        } else if (event.key === 'Enter' && activeIndex >= 0 && nodes[activeIndex]) {
          event.preventDefault();
          nodes[activeIndex].click();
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
      // A single-line input otherwise joins the street and city on a multiline paste.
      input.addEventListener('paste', function (event) {
        var text = event.clipboardData && event.clipboardData.getData('text/plain');
        if (!text || !/[\r\n]/.test(text)) return;
        event.preventDefault();
        input.setRangeText(text.trim().replace(/\s+/g, ' '), input.selectionStart, input.selectionEnd, 'end');
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
      function locality(item) {
        return [item.city, [item.province, item.postal_code].filter(Boolean).join(' '),
                item.country].filter(Boolean).join(', ');
      }
      function fullAddress(item) {
        return [item.address, locality(item)].filter(Boolean).join(', ');
      }
      // Keep each address scoped to its form, including contact dialogs.
      var fields = input.form.elements;
      var prefix = input.name.replace(/(property_)?address$/, '');
      var city = fields.namedItem(prefix + 'city');
      var postal = fields.namedItem(prefix + 'postal_code');
      var possible = wrapper.querySelector('[data-postal-possible]');
      var confirmCode = wrapper.querySelector('[data-postal-confirm]');
      var status = wrapper.querySelector('[data-postal-status]');
      var selected = null;
      var appliedCode = postal && input.value ? postal.value : '';
      var pendingAddress = null;
      var typed = false;

      function updatePostalControls() {
        status.textContent = '';
        var winnipeg = city ? /^winnipeg$/i.test(city.value.trim()) : selected && selected.city === 'Winnipeg';
        var code = postal ? postal.value.toUpperCase().replace(/\s/g, '') : selected && selected.postal_code;
        var hint = winnipeg && selected && selected.possible_code;
        var unverified = hint && code && hint.replace(' ', '') === code.replace(' ', '');
        if (possible) {
          possible.hidden = !(hint && !code);
          possible.textContent = possible.hidden ? '' : 'Possible postal code ' + hint + ' · Use this code';
        }
        if (unverified) status.textContent = 'Possible code only. Check before saving.';
        if (winnipeg && selected && selected.street_only) {
          status.textContent = 'Street matched. Check the house number and postal code.';
        }
        if (confirmCode) {
          confirmCode.hidden = !(winnipeg && postal && selected && (selected.inputAddress || selected.address) === input.value &&
            typeof selected.confirmed_code === 'string' && selected.confirmed_code.replace(' ', '') !== code &&
            /^R\d([ABCEGHJ-NPRSTVWXYZ]\d){2}$/.test(code));
        }
      }
      if (possible) {
        possible.addEventListener('click', function () {
          if (possible.hidden || !selected || !selected.possible_code) return;
          if (postal) {
            if (postal.value.trim() || input.value !== (selected.inputAddress || selected.address)) return;
            postal.value = selected.possible_code;
            postal.dispatchEvent(new Event('input', { bubbles: true }));
            postal.dispatchEvent(new Event('change', { bubbles: true }));
            appliedCode = selected.possible_code;
          } else {
            selected.postal_code = selected.possible_code;
            input.value = fullAddress(selected);
            updatePostalControls();
            input.dispatchEvent(new Event('change', { bubbles: true }));
          }
        });
      }
      function clearAppliedCode() {
        if (pendingAddress) pendingAddress.abort();
        if (postal && appliedCode && postal.value === appliedCode) postal.value = '';
        appliedCode = '';
        selected = null;
        updatePostalControls();
      }
      input.addEventListener('input', function () {
        typed = true;
        clearAppliedCode();
      });
      if (city) city.addEventListener('input', clearAppliedCode);
      if (postal) postal.addEventListener('input', function () {
        if (pendingAddress) pendingAddress.abort();
        appliedCode = '';
        updatePostalControls();
      });
      updatePostalControls();
      if (confirmCode && postal && city) {
        confirmCode.addEventListener('click', async function () {
          var item = selected;
          if (!item || confirmCode.hidden) return;
          var code = postal.value.trim().toUpperCase();
          if (!window.confirm('Have you verified ' + code + ' for ' + item.address +
              ', Winnipeg? Confirm for future searches by all staff and agents. Existing records will stay unchanged.')) return;
          confirmCode.disabled = true;
          try {
            var response = await fetch(confirmCode.dataset.postalConfirm, {
              method: 'POST',
              body: new URLSearchParams({
                csrfmiddlewaretoken: fields.namedItem('csrfmiddlewaretoken').value,
                address: item.address, city: city.value, postal_code: code, previous_code: item.confirmed_code
              })
            });
            var result = await response.json();
            if (selected !== item) return;
            if (!response.ok) {
              status.textContent = result.error || 'Could not confirm this code. Select the address again.';
              return;
            }
            item.confirmed_code = result.postal_code;
            delete item.possible_code;
            appliedCode = '';
            if (postal.value.trim().toUpperCase() === code) postal.value = result.postal_code;
            updatePostalControls();
            status.textContent = result.postal_code + ' confirmed for future searches.';
          } catch (error) {
            if (selected === item) status.textContent = 'Confirmation failed. Please try again.';
          } finally {
            confirmCode.disabled = false;
          }
        });
      }
      // A complete typed or pasted address can be left with Tab. Only an exact
      // match may fill empty fields without the user choosing a suggestion.
      async function checkExactAddress() {
        if (pendingAddress) pendingAddress.abort();
        var normalize = typed;
        typed = false;
        selected = null;
        updatePostalControls();
        var address = input.value.trim();
        if (!city || !postal || address.length < 3 || postal.value.trim() ||
            (city.value && city.value.trim().toLowerCase() !== 'winnipeg')) return;
        pendingAddress = new AbortController();
        var signal = pendingAddress.signal;
        try {
          var response = await fetch(url + '?exact=1&q=' + encodeURIComponent(address), { signal: signal });
          if (!response.ok) return;
          var item = (await response.json()).results[0];
          if (signal.aborted || !item || input.value.trim() !== address || postal.value.trim()) return;
          selected = item;
          if (normalize) input.value = item.address;
          selected.inputAddress = input.value;
          ['city', 'province', 'country', 'postal_code'].forEach(function (name) {
            var field = fields.namedItem(prefix + name);
            if (field && !field.value) field.value = item[name] || '';
          });
          appliedCode = postal.value;
          updatePostalControls();
        } catch (error) { /* Manual address entry remains available. */ }
      }
      input.addEventListener('address-prefilled', function () {
        appliedCode = postal ? postal.value : '';
        checkExactAddress();
      });
      input.addEventListener('focusout', function () {
        if (typed) checkExactAddress();
      });
      if (input.value) checkExactAddress();
      attachTypeahead(input, url, function (item) {
        return locality(item) + (item.street_only ? ' · Street only' : '');
      }, function (item) {
        if (pendingAddress) pendingAddress.abort();
        typed = false;
        appliedCode = item.postal_code || '';
        selected = item;
        input.value = city ? item.address : fullAddress(item);
        ['city', 'postal_code', 'province', 'country'].forEach(function (name) {
          var field = fields.namedItem(prefix + name);
          if (field) field.value = item[name] || '';
        });
        updatePostalControls();
        input.dispatchEvent(new Event('change', { bubbles: true }));
      });
    });

    // Clear only the local selection. Saved evidence has its own controls.
    document.addEventListener('change', function (event) {
      var input = event.target;
      if (!(input instanceof HTMLInputElement) || input.type !== 'file') return;
      if (input.removeSelection) {
        input.removeSelection.remove();
        delete input.removeSelection;
      }
      if (!input.files.length) return;
      var button = document.createElement('button');
      button.type = 'button';
      button.className = 'btn btn-ghost btn-sm';
      button.textContent = input.multiple ? 'Remove selected files' : 'Remove selected file';
      button.addEventListener('click', function () {
        input.value = '';
        var error = document.getElementById(input.getAttribute('aria-errormessage'));
        if (error) error.remove();
        input.removeAttribute('aria-invalid');
        input.removeAttribute('aria-errormessage');
        input.dispatchEvent(new Event('change', { bubbles: true }));
        input.focus();
      });
      input.removeSelection = button;
      input.after(button);
    });

    // Trust deposit/balance forms: show only fields relevant to the chosen
    // method (cheque-only fields for Cheque), keeping saved historical values.
    document.querySelectorAll('[data-trust-deposit-form]').forEach(function (form) {
      var methodSelect = form.querySelector('[data-trust-method]');
      function syncTrustMethod() {
        var reference = form.querySelector('[data-deposit-reference]');
        if (reference) {
          reference.hidden = methodSelect.value === 'e_transfer';
          reference.querySelector('input').disabled = reference.hidden;
        }
        var isCheque = (methodSelect.value || 'cheque') === 'cheque';
        form.querySelectorAll('[data-cheque-only]').forEach(function (block) {
          block.hidden = !isCheque;
          block.querySelectorAll('input, select, textarea').forEach(function (field) {
            if (field.name === 'csrfmiddlewaretoken') return;
            field.disabled = !isCheque;
          });
        });
      }
      if (methodSelect) {
        methodSelect.addEventListener('change', syncTrustMethod);
        syncTrustMethod();
      }

      // Keep the selected cheque in this form while correcting validation errors.
      form.addEventListener('submit', async function (event) {
        var scan = form.querySelector('[data-cheque-scan], input[type="file"][name="scan"]');
        if (!scan || scan.disabled || !scan.files.length || !window.fetch) return;
        event.preventDefault();
        if (form.dataset.saving) return;
        form.dataset.saving = 'true';
        var body = new FormData(form);
        var dialog = form.closest('dialog');
        dialog.querySelectorAll('.field-error').forEach(function (node) { node.remove(); });
        form.querySelectorAll('[aria-invalid="true"]').forEach(function (field) {
          field.removeAttribute('aria-invalid');
          field.removeAttribute('aria-errormessage');
        });
        function errorAt(field, message) {
          var error = document.createElement('p');
          error.className = 'field-error';
          error.setAttribute('role', 'alert');
          error.textContent = message;
          if (field && field.type !== 'hidden') {
            error.id = nextId('upload-error');
            field.setAttribute('aria-invalid', 'true');
            field.setAttribute('aria-errormessage', error.id);
            field.after(error);
          } else form.prepend(error);
        }
        try {
          var response = await fetch(form.action, {
            method: 'POST', body: body, headers: {'X-Trust-Upload': '1'}
          });
          if (response.redirected) {
            window.location.assign(response.url);
            return;
          }
          var result = await response.json();
          if (response.ok && result.redirect) {
            window.location.assign(result.redirect);
            return;
          }
          if (response.status !== 422 || !result.errors) throw new Error();
          Object.keys(result.errors).forEach(function (name) {
            errorAt(form.elements.namedItem(name), result.errors[name].join(' '));
          });
          focusError(form);
        } catch (error) {
          errorAt(null, 'Could not confirm the save. Check the file before retrying.');
          focusError(form);
        } finally {
          delete form.dataset.saving;
          form.dispatchEvent(new Event('trust:finished'));
        }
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
    var saveParty = document.querySelector('[data-save-buyer-seller]');
    if (roleSelect && saveParty) {
      const syncSaveParty = () => {
        saveParty.hidden = !['buyer', 'seller'].includes(roleSelect.value) ||
          Array.from(sourceSelects).some(source => source.value);
      };
      roleSelect.addEventListener('change', syncSaveParty);
      sourceSelects.forEach(source => source.addEventListener('change', syncSaveParty));
      syncSaveParty();
    }
    var detailFields = [
      'first_name', 'last_name', 'company', 'address', 'city', 'country',
      'province', 'postal_code', 'phone', 'mobile', 'email'
    ];
    sourceSelects.forEach(function (sourceSelect) {
      sourceSelect.addEventListener('change', function () {
        var option = sourceSelect.options[sourceSelect.selectedIndex];
        var form = sourceSelect.form;
        form.querySelectorAll('[data-contact-source]').forEach(function (other) {
          if (other !== sourceSelect) other.value = '';
        });
        form.elements.link_mode.value = sourceSelect.name === 'crm_source_contact' ? 'link_crm' : 'link';
        var search = form.querySelector('[data-contact-picker-input]');
        if (search) search.value = sourceSelect.value && option ? option.textContent.trim() : '';
        detailFields.forEach(function (field) {
          var input = form.elements.namedItem(field);
          if (!input) return;
          var value = option ? option.getAttribute('data-' + field.replace(/_/g, '-')) : '';
          input.value = value || '';
        });
        var address = form.elements.namedItem('address');
        if (address) address.dispatchEvent(new Event('address-prefilled'));
        form.dispatchEvent(new Event('input', { bubbles: true }));
      });
    });

    // Search saved contacts and sync the selected result into the source select.
    document.querySelectorAll('[data-contact-picker]').forEach(function (wrapper) {
      var input = wrapper.querySelector('[data-contact-picker-input]');
      var results = wrapper.querySelector('[data-contact-picker-results]');
      var url = wrapper.getAttribute('data-picker-url');
      var source = wrapper.closest('form') ? wrapper.closest('form').querySelector('[data-contact-source]') : document.querySelector('[data-contact-source]');
      if (!input || !results || !url || !source) return;
      var roleSelect = wrapper.closest('form') ? wrapper.closest('form').querySelector('[data-contact-role-select]') : document.querySelector('[data-contact-role-select]');
      var timer = null;
      var controller = null;
      function closeResults() {
        clearTimeout(timer);
        if (controller) controller.abort();
        results.classList.add('hidden');
        results.innerHTML = '';
      }
      function fetchResults() {
        if (controller) controller.abort();
        controller = new AbortController();
        var role = roleSelect ? roleSelect.value : '';
        fetch(url + '?q=' + encodeURIComponent(input.value.trim()) + (role ? '&role=' + encodeURIComponent(role) : ''), {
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
        closeResults();
        if (source.value || source.form.elements.crm_source_contact?.value) {
          var query = input.value;
          source.value = '';
          source.dispatchEvent(new Event('change', { bubbles: true }));
          input.value = query;
        }
        timer = setTimeout(fetchResults, 200);
      });
      input.addEventListener('focus', function () {
        if (!results.innerHTML) fetchResults();
      });
      results.addEventListener('click', function (event) {
        var payer = event.target.closest('[data-use-payer]');
        if (payer) {
          var fields = source.form.elements;
          source.value = '';
          fields.link_mode.value = 'new';
          fields.first_name.value = payer.dataset.firstName;
          fields.last_name.value = payer.dataset.lastName;
          input.value = [fields.first_name.value, fields.last_name.value].join(' ').trim();
          closeResults();
          fields.first_name.dispatchEvent(new Event('input', {bubbles: true}));
          return;
        }
        var button = event.target.closest('[data-select-contact]');
        if (!button || !source) return;
        var target = button.hasAttribute('data-crm-match') ? source.form.elements.crm_source_contact : source;
        target.value = button.getAttribute('data-select-contact');
        target.dispatchEvent(new Event('change', { bubbles: true }));
        closeResults();
        var form = wrapper.closest('form');
        if (form) form.dispatchEvent(new Event('input', { bubbles: true }));
      });
      if (roleSelect) {
        roleSelect.addEventListener('change', function () {
          closeResults();
          if (source.value) {
            source.value = '';
            source.dispatchEvent(new Event('change', { bubbles: true }));
          }
          if (input.value.trim().length >= 2) fetchResults();
        });
      }
      var form = wrapper.closest('form');
      if (form) {
        form.querySelectorAll('[data-use-saved-contact]').forEach(function (button) {
          button.addEventListener('click', function () {
            var contactId = button.getAttribute('data-use-saved-contact');
            if (!contactId || !source) return;
            source.value = contactId;
            source.dispatchEvent(new Event('change', { bubbles: true }));
            var linkMode = form.querySelector('input[name="link_mode"]');
            if (linkMode) linkMode.value = 'link';
            form.dispatchEvent(new Event('input', { bubbles: true }));
          });
        });
      }
      document.addEventListener('click', function (event) {
        if (!wrapper.contains(event.target)) closeResults();
      });
    });

    // Retire the previous server message when that date is edited.
    document.addEventListener('input', function (event) {
      var field = event.target;
      if (field.type !== 'date' || field.getAttribute('aria-invalid') !== 'true') return;
      var wrapper = field.closest('.min-w-0');
      if (field.name.endsWith('-actual_removal_date') && field.closest('[data-condition-row]')) {
        field.closest('[data-condition-row]').querySelectorAll('[data-removal-error]').forEach(function (el) { el.remove(); });
      } else if (wrapper && wrapper.querySelector(':scope > label[for]')?.control === field) {
        wrapper.querySelectorAll(':scope > .field-error').forEach(function (el) { el.remove(); });
      } else return;
      field.removeAttribute('aria-invalid');
      field.removeAttribute('aria-errormessage');
    });

    // Django marks invalid controls. Only associate hints in the field's own wrapper.
    document.querySelectorAll('.min-w-0 > label[for]').forEach(function (label) {
      var wrapper = label.parentElement;
      var control = label.control;
      if (!control || !wrapper.contains(control)) return;
      var ids = (control.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
      wrapper.querySelectorAll(':scope > .field-hint, :scope > .field-error').forEach(function (message) {
        if (!message.id) message.id = nextId('field-message');
        if (ids.indexOf(message.id) === -1) ids.push(message.id);
      });
      if (ids.length) control.setAttribute('aria-describedby', ids.join(' '));
    });
    if (!document.querySelector('dialog[open]')) focusError(document);

    // Leaving review must never approve a file just to save unsaved fields.
    var review = document.querySelector('[data-office-review]');
    if (review) {
      var reviewStart = serializeForm(review);
      var reviewing = true;
      window.addEventListener('beforeunload', function (event) {
        if (reviewing && reviewStart !== serializeForm(review)) {
          event.preventDefault();
          event.returnValue = '';
        }
      });
      review.addEventListener('submit', function () { reviewing = false; });
      var mode = review.elements.estimate_mode;
      var estimateLabel = review.querySelector('label[for="id_expected_agent_payout"]');
      function labelEstimate() {
        if (estimateLabel) estimateLabel.textContent = 'Expected Agent Payout ' +
          (mode.value === 'percent' ? '(% of sale price)' : '(CAD)');
      }
      mode.addEventListener('change', labelEstimate);
      labelEstimate();
    }

    // Unsaved-change tracking. Only real value changes count; ordinary focus,
    // blur or selecting an agent without changing the saved selection does not.
    var hasUnsavedChanges = false;
    var activeDirtyForm = null;
    var pendingNavigation = null;
    var allowUnload = false;
    var initialSnapshots = typeof WeakMap === 'function' ? new WeakMap() : null;
    var unsavedDialog = document.getElementById('unsaved-changes-dialog');

    function serializeForm(form) {
      var entries = [];
      try {
        new FormData(form).forEach(function (value, key) {
          if (value && typeof value === 'object' && 'name' in value) {
            value = 'file:' + value.name + ':' + value.size;
          }
          entries.push(key + '=' + String(value));
        });
      } catch (error) { return ''; }
      return entries.join('&');
    }
    function clearUnsavedChanges() {
      hasUnsavedChanges = false;
      activeDirtyForm = null;
      pendingNavigation = null;
      var bar = document.querySelector('[data-unsaved-bar]');
      if (bar) bar.classList.remove('is-visible');
    }
    document.querySelectorAll('[data-dirty-form]').forEach(function (form) {
      if (initialSnapshots) initialSnapshots.set(form, serializeForm(form));
      function syncDirty() {
        var original = initialSnapshots ? initialSnapshots.get(form) : '';
        var changed = serializeForm(form) !== original;
        if (changed) {
          hasUnsavedChanges = true;
          activeDirtyForm = form;
        } else if (activeDirtyForm === form) {
          hasUnsavedChanges = false;
          activeDirtyForm = null;
        }
      }
      function markIfOwnControl(event) {
        if (event.target.form && event.target.form !== form) return;
        if (event.target.closest && event.target.closest('[data-no-dirty]')) return;
        syncDirty();
      }
      form.addEventListener('input', markIfOwnControl);
      form.addEventListener('change', markIfOwnControl);
      form.addEventListener('submit', function () {
        allowUnload = true;
        clearUnsavedChanges();
      });
    });
    window.addEventListener('beforeunload', function (event) {
      if (!hasUnsavedChanges || allowUnload) return;
      event.preventDefault();
      event.returnValue = '';
    });

    function closeUnsavedDialog() {
      if (unsavedDialog && unsavedDialog.open) closeDialog(unsavedDialog);
    }
    if (unsavedDialog) {
      unsavedDialog.addEventListener('close', function () {
        pendingNavigation = null;
      });
    }
    function isInternalNavigationLink(link) {
      if (!link || !hasUnsavedChanges) return false;
      if (link.hasAttribute('data-no-unsaved') || link.closest('[data-no-unsaved]')) return false;
      if (link.target === '_blank' || link.hasAttribute('download')) return false;
      var rawHref = link.getAttribute('href') || '';
      if (!rawHref || rawHref.charAt(0) === '#' || rawHref.indexOf('javascript:') === 0
          || rawHref.indexOf('mailto:') === 0 || rawHref.indexOf('tel:') === 0) return false;
      if (link.closest('[data-internal-comment-form], [data-internal-notes]')) return false;
      return link.origin === window.location.origin;
    }
    document.addEventListener('click', function (event) {
      if (event.defaultPrevented || event.button !== 0) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      var link = event.target.closest('a[href]');
      if (!isInternalNavigationLink(link)) return;
      if (!unsavedDialog) return;
      event.preventDefault();
      pendingNavigation = link.href;
      openDialog(unsavedDialog);
    });
    function saveFormThenContinue(form, targetUrl) {
      if (!form) { window.location.href = targetUrl; return; }
      if (typeof form.reportValidity === 'function' && !form.checkValidity()) {
        form.reportValidity();
        var firstInvalid = form.querySelector(':invalid');
        if (firstInvalid && firstInvalid.focus) firstInvalid.focus();
        return false;
      }
      if (form.hasAttribute('data-next-redirect')) {
        var nextInput = form.querySelector('input[name="next"]');
        if (nextInput) {
          var nextValue = targetUrl || '';
          try {
            var target = new URL(targetUrl, window.location.origin);
            if (target.origin === window.location.origin) {
              nextValue = target.pathname + target.search + target.hash;
            }
          } catch (error) { /* keep original */ }
          nextInput.value = nextValue;
        }
        if (form.querySelector('[data-draft-contacts]')) {
          form.requestSubmit();
          return true;
        }
        allowUnload = true;
        hasUnsavedChanges = false;
        form.submit();
        return true;
      }
      hasUnsavedChanges = false;
      allowUnload = true;
      var method = (form.getAttribute('method') || 'GET').toUpperCase();
      if (method !== 'POST') { window.location.href = targetUrl; return true; }
      var action = form.getAttribute('action') || window.location.href;
      fetch(action, {
        method: 'POST',
        body: new FormData(form),
        credentials: 'same-origin',
        redirect: 'follow',
        headers: { 'X-Requested-With': 'XMLHttpRequest' },
      }).then(function (response) {
        return response.text().then(function (html) {
          var doc = null;
          try { doc = new DOMParser().parseFromString(html, 'text/html'); } catch (error) { doc = null; }
          var failed = !response.ok || (doc && doc.querySelector('[data-dirty-form]')
            && doc.querySelector('.field-error, .error-summary, [data-error-summary], [role="alert"]'));
          if (failed) {
            window.location.href = response.url;
          } else {
            window.location.href = targetUrl;
          }
        });
      }).catch(function () {
        form.submit();
      });
      return true;
    }
    if (unsavedDialog) {
      unsavedDialog.querySelectorAll('[data-unsaved-cancel]').forEach(function (button) {
        button.addEventListener('click', function (event) {
          event.preventDefault();
          pendingNavigation = null;
          closeUnsavedDialog();
          if (activeDirtyForm) {
            var firstControl = activeDirtyForm.querySelector('input:not([type="hidden"]), select, textarea');
            if (firstControl) firstControl.focus();
          }
        });
      });
      var discardButton = unsavedDialog.querySelector('[data-unsaved-discard]');
      if (discardButton) discardButton.addEventListener('click', function (event) {
        event.preventDefault();
        var targetUrl = pendingNavigation;
        clearUnsavedChanges();
        allowUnload = true;
        if (unsavedDialog.open) closeDialog(unsavedDialog);
        if (targetUrl) window.location.href = targetUrl;
      });
      var saveButton = unsavedDialog.querySelector('[data-unsaved-save]');
      if (saveButton) saveButton.addEventListener('click', function (event) {
        event.preventDefault();
        var targetUrl = pendingNavigation;
        var form = activeDirtyForm;
        if (form && typeof form.checkValidity === 'function' && !form.checkValidity()) {
          if (unsavedDialog.open) closeDialog(unsavedDialog);
          form.reportValidity();
          var firstInvalid = form.querySelector(':invalid');
          if (firstInvalid && firstInvalid.focus) firstInvalid.focus();
          return;
        }
        if (!saveFormThenContinue(form, targetUrl)) return;
        if (unsavedDialog.open) closeDialog(unsavedDialog);
      });
    }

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
      form.addEventListener('submit', function (event) {
        // Preserve the clicked submit button's name/value. Disabling the
        // submitter during the submit event would otherwise remove values
        // such as action=submit_review from the posted form data.
        var submitter = event.submitter || null;
        if (submitter && submitter.name) {
          var carrier = form.querySelector('input[type="hidden"][data-submitter-value]');
          if (!carrier) {
            carrier = document.createElement('input');
            carrier.type = 'hidden';
            carrier.setAttribute('data-submitter-value', '');
            form.appendChild(carrier);
          }
          carrier.name = submitter.name;
          carrier.value = submitter.value;
        }
        button.disabled = true;
        button.setAttribute('aria-busy', 'true');
        if (label) label.textContent = 'Saving…';
        else if (originalTextNode) originalTextNode.textContent = ' Saving…';
        else button.textContent = 'Saving…';
      });
      form.addEventListener('htmx:afterRequest', restore);
      form.addEventListener('trust:finished', restore);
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

    var reminders = document.getElementById('contact-reminders');
    if (reminders && location.hash === '#reminder-box') reminders.open = true;
    var profileStatus = document.getElementById('profile-status');
    if (profileStatus) profileStatus.addEventListener('change', function () {
      profileStatus.form.requestSubmit();
    });
    var historyList = document.querySelector('[data-private-history]');
    if (historyList) historyList.scrollTop = historyList.scrollHeight;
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

    // Filter dropdowns use fixed positioning when opened so they are never
    // clipped by cards/table wrappers or hidden behind sticky headers.
    document.querySelectorAll('details.filter-dropdown').forEach(function (details) {
      var summary = details.querySelector('summary');
      var popover = details.querySelector('.filter-popover');
      if (!summary || !popover) return;
      function positionPopover() {
        if (!details.open) return;
        var rect = summary.getBoundingClientRect();
        var width = Math.min(480, window.innerWidth - 24);
        var left = Math.min(window.innerWidth - width - 12, Math.max(12, rect.right - width));
        popover.classList.add('is-fixed');
        popover.style.width = width + 'px';
        popover.style.left = left + 'px';
        popover.style.top = (rect.bottom + 8) + 'px';
      }
      details.addEventListener('toggle', function () {
        if (details.open) positionPopover();
        else {
          popover.classList.remove('is-fixed');
          popover.style.width = '';
          popover.style.left = '';
          popover.style.top = '';
        }
      });
      window.addEventListener('scroll', positionPopover, true);
      window.addEventListener('resize', function () {
        if (details.open) positionPopover();
      });
    });

    // For You carousel: switch pending submissions in place without changing
    // review state or posting anything.
    document.querySelectorAll('[data-for-you]').forEach(function (card) {
      var slides = Array.prototype.slice.call(card.querySelectorAll('[data-for-you-slide]'));
      var prev = card.querySelector('[data-for-you-prev]');
      var next = card.querySelector('[data-for-you-next]');
      if (slides.length < 2 || !prev || !next) return;
      var index = 0;
      function show(nextIndex) {
        index = (nextIndex + slides.length) % slides.length;
        slides.forEach(function (slide, i) {
          slide.hidden = i !== index;
          slide.classList.remove('for-you-slide-enter');
          if (i === index) {
            void slide.offsetWidth;
            slide.classList.add('for-you-slide-enter');
          }
        });
      }
      prev.addEventListener('click', function () { show(index - 1); });
      next.addEventListener('click', function () { show(index + 1); });
    });

    // Row actions menus use fixed positioning when opened so table overflow
    // containers never clip the dropdown. Document-level hooks also cover
    // results replaced by the HTMX search/filter partial.
    function resetRowActionMenu(details) {
      if (!details) return;
      var menu = details.querySelector('.row-actions-menu');
      if (!menu) return;
      menu.classList.remove('is-fixed');
      menu.style.left = '';
      menu.style.top = '';
    }
    function closeRowActionMenu(details, restoreFocus) {
      if (!details) return;
      var summary = details.querySelector('summary');
      var wasOpen = details.open;
      if (wasOpen) details.open = false;
      resetRowActionMenu(details);
      if (restoreFocus && wasOpen && summary) summary.focus();
    }
    function positionRowActionMenu(details) {
      if (!details || !details.open) return;
      var summary = details.querySelector('summary');
      var menu = details.querySelector('.row-actions-menu');
      if (!summary || !menu) return;
      menu.classList.add('is-fixed');
      var rect = summary.getBoundingClientRect();
      var gap = 6;
      var margin = 12;
      var width = menu.offsetWidth || 208;
      var height = menu.offsetHeight || 0;
      var left = rect.left;
      if (left + width > window.innerWidth - margin) left = window.innerWidth - margin - width;
      if (left < margin) left = margin;
      var top = rect.bottom + gap;
      if (top + height > window.innerHeight - margin) {
        var above = rect.top - gap - height;
        if (above >= margin) top = above;
        else top = Math.max(margin, window.innerHeight - margin - height);
      }
      menu.style.left = Math.round(left) + 'px';
      menu.style.top = Math.round(top) + 'px';
    }
    function syncRowActionMenu(details) {
      if (!details) return;
      if (details.open) {
        document.querySelectorAll('details[data-row-actions][open]').forEach(function (other) {
          if (other !== details) closeRowActionMenu(other, false);
        });
        positionRowActionMenu(details);
      } else {
        resetRowActionMenu(details);
      }
    }
    document.addEventListener('toggle', function (event) {
      var target = event.target;
      if (!target || !target.matches || !target.matches('details[data-row-actions]')) return;
      syncRowActionMenu(target);
    }, true);
    document.addEventListener('click', function (event) {
      var summary = event.target.closest && event.target.closest('details[data-row-actions] > summary');
      if (!summary) return;
      var details = summary.parentElement;
      window.setTimeout(function () { syncRowActionMenu(details); }, 0);
    });
    document.addEventListener('click', function (event) {
      var closer = event.target.closest && event.target.closest('[data-close-row-actions]');
      if (!closer) return;
      var details = closer.closest('details[data-row-actions]');
      if (!details) return;
      event.preventDefault();
      closeRowActionMenu(details, true);
    });
    window.addEventListener('scroll', function () {
      document.querySelectorAll('details[data-row-actions][open]').forEach(positionRowActionMenu);
    }, true);
    window.addEventListener('resize', function () {
      document.querySelectorAll('details[data-row-actions][open]').forEach(positionRowActionMenu);
    });

    // Multi-agent tags picker: hidden real select remains the submitted value.
    document.querySelectorAll('[data-agent-multi-picker]').forEach(function (picker) {
      var target = picker.querySelector('select');
      var searchWrap = picker.querySelector('[data-agent-search-wrap]');
      var addButton = picker.querySelector('[data-agent-add-toggle]');
      var tagsContainer = picker.querySelector('[data-agent-tags]');
      var input = picker.querySelector('[data-combo-multi-search]');
      var menu = picker.querySelector('[data-typeahead-menu]');
      if (!target || !searchWrap || !addButton || !tagsContainer || !input || !menu) return;
      prepareTypeahead(input, menu);
      var palette = ['agent-tag-2', 'agent-tag-3', 'agent-tag-4', 'agent-tag-5', 'agent-tag-6', 'agent-tag-1'];
      var options = Array.prototype.slice.call(target.options).filter(function (option) {
        return !!option.value;
      }).map(function (option) {
        return { value: option.value, label: option.textContent.trim() };
      });
      function selectedValues() {
        return Array.prototype.slice.call(target.options)
          .filter(function (option) { return option.selected; })
          .map(function (option) { return option.value; });
      }
      function closeMenu() {
        menu.classList.add('hidden');
        menu.innerHTML = '';
        input.setAttribute('aria-expanded', 'false');
      }
      function renderTags() {
        tagsContainer.innerHTML = '';
        var selected = selectedValues();
        selected.forEach(function (value) {
          var option = target.querySelector('option[value="' + value + '"]');
          if (!option) return;
          var label = option.textContent.trim();
          var name = label.split(' — ')[0];
          var tag = document.createElement('span');
          tag.className = 'agent-tag ' + palette[selected.indexOf(value) % palette.length];
          tag.title = label;
          var text = document.createElement('span');
          text.textContent = name;
          tag.appendChild(text);
          var remove = document.createElement('button');
          remove.type = 'button';
          remove.className = 'agent-tag-remove';
          remove.setAttribute('aria-label', 'Remove ' + name);
          remove.textContent = '×';
          remove.addEventListener('click', function () {
            option.selected = false;
            target.dispatchEvent(new Event('change', { bubbles: true }));
            renderTags();
          });
          tag.appendChild(remove);
          tagsContainer.appendChild(tag);
        });
      }
      function renderMenu() {
        var term = input.value.trim().toLowerCase();
        if (!term) { closeMenu(); return; }
        var already = selectedValues();
        var matches = options.filter(function (option) {
          return already.indexOf(option.value) === -1
            && (option.label.toLowerCase().indexOf(term) !== -1
              || option.label.replace(/ — /g, ' ').toLowerCase().indexOf(term) !== -1);
        });
        menu.innerHTML = '';
        if (!matches.length) {
          var empty = document.createElement('div');
          empty.className = 'typeahead-empty';
          empty.textContent = 'No agents match';
          menu.appendChild(empty);
        } else {
          matches.forEach(function (option) {
            var button = document.createElement('button');
            button.type = 'button';
            button.className = 'typeahead-item';
            button.textContent = option.label;
            button.addEventListener('mousedown', function (event) {
              event.preventDefault();
              var real = Array.prototype.slice.call(target.options).filter(function (opt) {
                return opt.value === option.value;
              })[0];
              if (real) real.selected = true;
              target.dispatchEvent(new Event('change', { bubbles: true }));
              input.value = '';
              closeMenu();
              searchWrap.classList.add('hidden');
              addButton.classList.remove('hidden');
              renderTags();
            });
            menu.appendChild(button);
          });
        }
        menu.classList.remove('hidden');
        input.setAttribute('aria-expanded', 'true');
      }
      addButton.addEventListener('click', function () {
        searchWrap.classList.remove('hidden');
        addButton.classList.add('hidden');
        input.value = '';
        input.focus();
      });
      input.addEventListener('input', renderMenu);
      input.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') {
          closeMenu();
          searchWrap.classList.add('hidden');
          addButton.classList.remove('hidden');
        }
      });
      document.addEventListener('click', function (event) {
        if (!picker.contains(event.target)) closeMenu();
      });
      renderTags();
    });

    // Dynamic conditions rows (Add Condition categories; remove on hover/touch/keyboard).
    document.querySelectorAll('[data-condition-add-wrap]').forEach(function (wrap) {
      var toggle = wrap.querySelector('[data-condition-add-toggle]');
      var menu = wrap.querySelector('[data-condition-add-menu]');
      if (!toggle || !menu) return;
      toggle.addEventListener('click', function (event) {
        event.stopPropagation();
        var opening = menu.classList.contains('hidden');
        menu.classList.toggle('hidden', !opening);
        toggle.setAttribute('aria-expanded', opening ? 'true' : 'false');
      });
      document.addEventListener('click', function (event) {
        if (!wrap.contains(event.target)) {
          menu.classList.add('hidden');
          toggle.setAttribute('aria-expanded', 'false');
        }
      });
      menu.querySelectorAll('[data-condition-add]').forEach(function (button) {
        button.addEventListener('click', function () {
          var rows = wrap.closest('form').querySelector('[data-condition-rows]');
          var template = wrap.closest('form').querySelector('[data-condition-template]');
          if (!rows || !template) return;
          var totalInput = wrap.closest('form').querySelector('input[name$="-TOTAL_FORMS"]');
          var total = totalInput ? parseInt(totalInput.value, 10) || 0 : rows.children.length;
          var html = template.innerHTML.replace(/__prefix__/g, String(total));
          var holder = document.createElement('div');
          holder.innerHTML = html.trim();
          var row = holder.firstElementChild;
          if (!row) return;
          var typeSelect = row.querySelector('select[name$="-condition_type"]');
          var typeValue = button.getAttribute('data-condition-add') || 'mortgage';
          if (typeSelect) typeSelect.value = typeValue;
          var labelMap = { mortgage: 'Mortgage', inspection: 'Inspection', lawyer: 'Lawyer Approval', other: 'Other' };
          var labelNode = row.querySelector('[data-condition-label]');
          if (labelNode) labelNode.textContent = labelMap[typeValue] || typeValue;
          var customWrap = row.querySelector('[data-condition-custom]');
          if (customWrap) customWrap.hidden = typeValue !== 'other';
          rows.appendChild(row);
          if (totalInput) totalInput.value = total + 1;
          menu.classList.add('hidden');
          toggle.setAttribute('aria-expanded', 'false');
          var dateInput = row.querySelector('input[type="date"]');
          if (dateInput) dateInput.focus();
          row.dispatchEvent(new Event('change', { bubbles: true }));
        });
      });
    });
    document.addEventListener('change', function (event) {
      var target = event.target;
      if (target.matches && target.matches('select[name$="-condition_type"]')) {
        var row = target.closest('[data-condition-row]');
        var customWrap = row ? row.querySelector('[data-condition-custom]') : null;
        if (customWrap) customWrap.hidden = target.value !== 'other';
      }
      if (target.matches && target.matches('select[name="condition_type"]')) {
        var form = target.closest('form');
        var custom = form ? form.querySelector('[data-condition-custom]') : null;
        if (custom && target.name === 'condition_type') custom.hidden = target.value !== 'other';
      }
      if (target.matches && target.matches('[data-autosubmit-change]')) {
        var form = target.closest('form');
        if (form && typeof form.requestSubmit === 'function') form.requestSubmit();
      }
    });
    document.addEventListener('click', function (event) {
      var remove = event.target.closest('[data-condition-remove]');
      if (!remove) return;
      var row = remove.closest('[data-condition-row]');
      if (!row) return;
      var deleteBox = row.querySelector('[data-condition-delete]');
      var hasExistingId = row.querySelector('input[name$="-id"][value]');
      if (deleteBox && hasExistingId && hasExistingId.value) {
        deleteBox.checked = true;
        row.hidden = true;
      } else {
        if (row.parentElement) row.parentElement.removeChild(row);
      }
    });

    document.querySelectorAll('[data-link-file]').forEach(function (form) {
      var search = form.querySelector('[data-file-search]');
      if (!search) return;
      var files = form.elements.file;
      var role = form.querySelector('[data-link-role]');
      var notice = form.querySelector('[data-link-notice]');
      var sale = form.querySelector('[data-repeat-sale]');
      var base = sale.href;
      function updateFile() {
        var selected = files.selectedOptions[0];
        var linked = selected && selected.dataset.linked;
        role.hidden = !selected || selected.dataset.side !== 'dual' || !!linked;
        form.elements.role.required = !role.hidden;
        notice.hidden = !linked;
        sale.hidden = linked !== 'buyer';
        form.querySelector('[type="submit"]').disabled = !!linked;
        if (linked) {
          notice.textContent = linked === 'buyer'
            ? 'Already linked as Buyer. Are they now selling this home?'
            : 'Already linked as Seller. Choose another file or create a new transaction if their role has changed.';
          sale.href = base + '&previous=' + encodeURIComponent(selected.value);
        }
      }
      search.addEventListener('input', function () {
        var term = search.value.trim().toLowerCase();
        var count = 0;
        files.value = '';
        Array.from(files.options).forEach(function (option) {
          option.hidden = !!option.value && !option.textContent.toLowerCase().includes(term);
          if (!option.hidden && option.value) count++;
        });
        files.options[0].textContent = count ? 'Select a file' : 'No matching files';
        files.size = term && count ? Math.min(6, count + 1) : 1;
        files.style.height = files.size > 1 ? 'auto' : '';
        updateFile();
      });
      files.addEventListener('change', updateFile);
      updateFile();
    });

    // One search per represented side. The first selection remains the primary
    // contact, and all IDs go through the existing agent-scoped draft fields.
    document.querySelectorAll('[data-draft-contacts]').forEach(function (root) {
      const draft = root.closest('form');
      const side = draft.elements.representation;
      const primary = draft.elements.primary_crm_contact;
      const role = draft.elements.primary_crm_contact_role;
      const extra = root.querySelector('[data-extra-ids]');
      const contacts = new Map(JSON.parse(root.querySelector('script').textContent).map(c => [String(c.id), c]));
      const selected = new Map();
      const pending = new Set();
      const groups = Array.from(root.querySelectorAll('[data-party]'));
      root.querySelectorAll('[data-remove-names]').forEach(button => {
        button.addEventListener('click', function () {
          button.closest('[data-pending-names]').remove();
          primary.dispatchEvent(new Event('change', {bubbles: true}));
        });
      });

      function fileRole(personRole) {
        return side.value === 'dual' ? personRole : side.value;
      }
      if (contacts.has(primary.value)) selected.set(primary.value, fileRole(role.value || 'buyer'));
      extra.querySelectorAll('input').forEach(function (field) {
        if (contacts.has(field.value)) selected.set(field.value,
          fileRole(field.name === 'additional_sellers' ? 'seller' : 'buyer'));
      });

      function syncContacts() {
        extra.replaceChildren();
        primary.value = '';
        role.value = '';
        selected.forEach(function (personRole, id) {
          if (!primary.value) {
            primary.value = id;
            role.value = personRole;
          } else {
            const field = document.createElement('input');
            field.type = 'hidden';
            field.name = side.value === 'dual' && personRole === 'seller' ? 'additional_sellers' : 'additional_contacts';
            field.value = id;
            extra.appendChild(field);
          }
        });
        primary.dispatchEvent(new Event('change', {bubbles: true}));
        renderContacts();
      }
      function renderContacts() {
        groups.forEach(function (group) {
          const party = group.dataset.party;
          group.hidden = side.value !== 'dual' && side.value !== party;
          const add = group.querySelector('[data-add-another]');
          const search = group.querySelector('[data-party-search]');
          group.querySelectorAll('[data-picked]').forEach(tag => tag.remove());
          selected.forEach(function (personRole, id) {
            if (personRole !== party) return;
            const person = contacts.get(id);
            const tag = document.createElement('span');
            tag.dataset.picked = id;
            tag.className = 'agent-tag max-w-full ' + (party === 'seller' ? 'agent-tag-2' : 'agent-tag-1');
            tag.title = [person.name, person.email, person.phone].filter(Boolean).join(' · ');
            const label = document.createElement('span');
            label.className = 'truncate';
            label.textContent = person.name;
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.className = 'agent-tag-remove shrink-0';
            remove.setAttribute('aria-label', 'Remove ' + person.name + ' from this file');
            remove.textContent = '×';
            remove.addEventListener('click', function () {
              selected.delete(id);
              syncContacts();
              (add.hidden ? search.querySelector('input') : add).focus();
            });
            tag.append(label, remove);
            add.before(tag);
          });
          const hasPeople = !!add.previousElementSibling;
          search.hidden = hasPeople && !group.hasAttribute('data-searching');
          search.classList.toggle('mt-2', hasPeople);
          add.hidden = !search.hidden;
        });
        const warning = root.querySelector('[data-voided-primary-contact]');
        if (warning) warning.hidden = !selected.has(root.dataset.inactive);
      }
      function clean(value) { return value.trim().replace(/\s+/g, ' '); }
      function phoneDigits(value) {
        return /^[\d(). +\-]+$/.test(value) ? value.replace(/\D/g, '') : '';
      }
      function matches(name) {
        const term = name.toLowerCase();
        const digits = phoneDigits(term);
        return Array.from(contacts.values()).filter(c => String(c.id) !== root.dataset.inactive &&
          (clean(c.name).toLowerCase().includes(term) || c.email.toLowerCase().includes(term) ||
           (digits && c.phone.replace(/\D/g, '').includes(digits))));
      }
      function isName(name) {
        return /\p{L}/u.test(name) && !/[@<>/\\]/u.test(name);
      }
      groups.forEach(function (group) {
        const input = group.querySelector('input');
        const menu = group.querySelector('.typeahead-menu');
        const message = group.querySelector('[role="alert"]');
        const newParty = group.querySelector('[data-new-party]');
        const add = group.querySelector('[data-add-another]');
        const addPerson = group.querySelector('[data-add-party]');
        let index = -1;
        prepareTypeahead(input, menu);
        function close(keepHint = false) {
          index = -1;
          if (!keepHint) newParty.hidden = true;
          menu.hidden = true;
          menu.replaceChildren();
          clearActiveOption(input);
          setTypeaheadOpen(input, menu, false);
        }
        function error(text) {
          message.textContent = text;
          message.hidden = !text;
          input.setAttribute('aria-invalid', text ? 'true' : 'false');
        }
        function choose(person) {
          const id = String(person.id);
          if (!selected.has(id)) selected.set(id, fileRole(group.dataset.party));
          input.value = '';
          addPerson.hidden = true;
          group.removeAttribute('data-searching');
          close();
          error('');
          syncContacts();
        }
        async function createPerson(name) {
          input.readOnly = true;
          addPerson.disabled = true;
          input.setAttribute('aria-busy', 'true');
          try {
            const response = await fetch(root.dataset.draftContacts, {
              method: 'POST', credentials: 'same-origin',
              body: new URLSearchParams({name, csrfmiddlewaretoken: draft.elements.csrfmiddlewaretoken.value}),
            });
            const data = await response.json();
            if (!response.ok) throw new Error();
            data.contacts.forEach(person => contacts.set(String(person.id), person));
            if (data.contacts.length === 1) choose(data.contacts[0]);
            else error('Several contacts have this name. Select one from the list.');
          } catch {
            error('Could not save this contact. Click Add to retry or clear the name.');
          } finally {
            input.readOnly = false;
            addPerson.disabled = false;
            newParty.hidden = true;
            input.removeAttribute('aria-busy');
          }
        }
        function finish(explicit = false) {
          // Don't shift the Save button between pointer down and click.
          close(true);
          const name = clean(input.value);
          if (input.readOnly || !name) return;
          const found = matches(name);
          const term = name.toLowerCase();
          const digits = phoneDigits(term);
          const exact = found.filter(c => clean(c.name).toLowerCase() === term ||
            (explicit && (c.email.toLowerCase() === term || (digits && c.phone.replace(/\D/g, '') === digits))));
          if (exact.length === 1) return choose(exact[0]);
          // Only an explicit Add can create a name that overlaps another result.
          if (!explicit && found.length) return;
          if (exact.length > 1 || !isName(name)) {
            if (explicit) {
              error(exact.length > 1 ? 'Choose the right contact below.' : 'Enter a name or select a matching contact.');
              input.focus();
              suggest();
            }
            return;
          }
          error('');
          const saving = createPerson(name);
          pending.add(saving);
          saving.finally(() => pending.delete(saving));
        }
        function suggest() {
          close();
          const name = clean(input.value);
          // Leave room for the new button above the floating notification bell.
          if (name && addPerson.hidden && input.getBoundingClientRect().bottom > window.innerHeight - 96) {
            input.scrollIntoView({block: 'center', behavior: 'instant'});
          }
          addPerson.hidden = !name;
          if (!name || input.readOnly) return;
          const found = matches(name);
          if (!found.length) {
            newParty.hidden = !isName(name);
            return;
          }
          const options = found.filter(c => !selected.has(String(c.id))).slice(0, 10);
          if (!options.length) {
            const empty = document.createElement('div');
            empty.className = 'typeahead-empty';
            empty.textContent = 'Already added to this file.';
            menu.appendChild(empty);
          }
          options.forEach(function (person, i) {
            const button = document.createElement('button');
            button.type = 'button';
            button.tabIndex = -1;
            button.id = menu.id + '-' + i;
            button.className = 'typeahead-item break-words';
            button.setAttribute('role', 'option');
            button.textContent = person.name;
            if (person.email || person.phone) {
              const detail = document.createElement('span');
              detail.className = 'block text-xs text-ink-3';
              detail.textContent = [person.email, person.phone].filter(Boolean).join(' · ');
              button.appendChild(detail);
            }
            button.addEventListener('mousedown', event => event.preventDefault());
            button.addEventListener('click', () => choose(person));
            menu.appendChild(button);
          });
          menu.hidden = false;
          setTypeaheadOpen(input, menu, true);
        }
        add.addEventListener('click', function () {
          group.setAttribute('data-searching', '');
          renderContacts();
          input.focus();
        });
        input.addEventListener('input', function () { error(''); suggest(); });
        input.addEventListener('focus', suggest);
        addPerson.addEventListener('mousedown', event => event.preventDefault());
        addPerson.addEventListener('click', () => finish(true));
        group.addEventListener('focusout', function (event) {
          if (event.target === input) finish();
        });
        input.addEventListener('keydown', function (event) {
          if (event.isComposing) return;
          const items = menu.querySelectorAll('[role="option"]');
          if (event.key === 'Escape' && !input.readOnly) {
            event.preventDefault();
            input.value = '';
            addPerson.hidden = true;
            close();
            error('');
            group.removeAttribute('data-searching');
            renderContacts();
          } else if (event.key === 'Enter') {
            event.preventDefault();
            // A partial name is not a selection. Enter follows Add unless the
            // agent highlighted a result or found one phone/email match.
            if (index >= 0) items[index].click();
            else if (items.length === 1 && !isName(clean(input.value))) items[0].click();
            else finish(true);
          } else if (items.length && ['ArrowDown', 'ArrowUp'].includes(event.key)) {
            event.preventDefault();
            index = event.key === 'ArrowDown' ? Math.min(index + 1, items.length - 1) : Math.max(index - 1, 0);
            setActiveOption(input, menu, items, index);
            items.forEach((item, i) => item.classList.toggle('bg-accent-soft', i === index));
            items[index].scrollIntoView({block: 'nearest'});
          }
        });
      });
      side.addEventListener('change', function () {
        selected.forEach((personRole, id) => selected.set(id, fileRole(personRole)));
        syncContacts();
      });
      // Clicking Save often blurs the search and submits in the same tick.
      let waiting = false;
      draft.addEventListener('submit', function (event) {
        if (root.contains(document.activeElement) && document.activeElement.type === 'search') {
          document.activeElement.blur();
        }
        const unresolved = groups.find(g => !g.hidden && clean(g.querySelector('input').value));
        if (!pending.size && !unresolved && !waiting) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        if (waiting) return;
        if (pending.size) {
          waiting = true;
          Promise.all(pending).then(function () {
            waiting = false;
            draft.requestSubmit(event.submitter || undefined);
          });
        } else {
          const message = unresolved.querySelector('[role="alert"]');
          if (message.hidden) {
            message.textContent = 'Select a contact, click Add or clear the search.';
            message.hidden = false;
          }
          const input = unresolved.querySelector('input');
          input.setAttribute('aria-invalid', 'true');
          input.focus();
        }
      }, true);
      renderContacts();
    });

    // Update the existing bell and open histories without replacing either composer.
    const alerts = document.querySelector('[data-message-alerts]');
    if (alerts && alerts.dataset.viewer) {
      const bell = document.querySelector('.notification-fab');
      const dot = bell.querySelector('.notification-fab-dot');
      const empty = document.querySelector('[data-notifications-empty]');
      const notices = document.querySelector('[data-file-notices]');
      const queueBadges = document.querySelectorAll('[data-queue-badge]');
      const reviewBadge = document.querySelector('[data-unread-reviews]');
      const homeChat = document.querySelector('[data-home-chat]');
      const payment = document.querySelector('[data-payment-file]');
      const agentStatus = document.querySelector('[data-agent-status]');
      const chat = document.querySelector('[data-review-history]');
      const notes = document.querySelector('[data-internal-comment-list]');
      const composer = document.getElementById('review-composer');
      const headers = {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json'};
      let polling = false;
      let reading = false;
      let sending = false;
      let stopped = false;
      let previousAlerts;
      let previousNotices;
      let readVersion = 0;

      function updateBell() {
        const messages = alerts.querySelectorAll('[data-message-id]:not([data-seen])');
        const count = Number(alerts.dataset.otherCount) + messages.length + notices.querySelectorAll('[data-notice]').length;
        alerts.hidden = !alerts.childElementCount;
        notices.hidden = !notices.childElementCount;
        if (empty) empty.hidden = !alerts.hidden || !notices.hidden;
        if (queueBadges.length) {
          const unread = notices.querySelectorAll('[data-queue-notice][data-notice]').length;
          queueBadges.forEach(function (badge) {
            badge.hidden = !unread;
            badge.textContent = String(unread);
            badge.setAttribute('aria-label', unread + ' unread file updates');
          });
        }
        if (reviewBadge) {
          const reviews = notices.querySelectorAll('[data-queue-notice="review"]');
          const unread = Array.from(reviews).filter(item => item.dataset.notice).length;
          const card = document.getElementById('pending-summary');
          card.classList.toggle('dashboard-status-card-alert', !!unread);
          card.querySelector('.dashboard-status-value').textContent = String(reviews.length);
          reviewBadge.hidden = !unread;
          reviewBadge.textContent = String(unread);
          reviewBadge.setAttribute('aria-label', unread + ' unread submissions');
        }
        dot.hidden = !count;
        dot.textContent = count > 9 ? '9+' : String(count);
        bell.setAttribute('aria-label', count ? 'Notifications (' + count + ')' : 'Notifications');
      }
      function updateHomeChat() {
        if (!homeChat) return;
        const list = homeChat.querySelector('ul');
        list.replaceChildren();
        alerts.querySelectorAll('[data-summary]').forEach(function (item) {
          const link = document.createElement('a');
          link.href = item.querySelector('a').href;
          link.dataset.homeMessage = item.dataset.messageId;
          link.className = 'block rounded-xl bg-accent-soft p-2 text-sm text-accent';
          link.textContent = item.dataset.summary;
          list.appendChild(document.createElement('li')).appendChild(link);
        });
        homeChat.hidden = !list.childElementCount;
      }
      async function acknowledge(event) {
        const row = event.target.closest('[data-queue-key], [data-home-message]');
        let item = event.target.closest('[data-read-url][data-notice], [data-read-url][data-message-id]');
        if (row?.dataset.queueKey) {
          // A row from before resubmission must never clear a newer alert.
          item = notices.querySelector('[data-notice="' + CSS.escape(row.dataset.queueKey) + '"]');
        } else if (row?.dataset.homeMessage) {
          item = alerts.querySelector('[data-read-url][data-message-id="' + row.dataset.homeMessage + '"]');
        }
        if (!item || item.dataset.reading || stopped) return;
        item.dataset.reading = '1';
        const body = new FormData();
        body.set('csrfmiddlewaretoken', document.querySelector('[name="csrfmiddlewaretoken"]').value);
        body.set('viewer', alerts.dataset.viewer);
        if (item.dataset.notice) body.set('notice', item.dataset.notice);
        else {
          body.set('through', item.dataset.messageId);
          body.set('single', '1');
        }
        try {
          const response = await fetch(item.dataset.readUrl, {method: 'POST', headers, body, keepalive: true});
          if (!response.ok || response.redirected) return;
          readVersion++;
          item.classList.remove('bg-accent-soft');
          row?.classList.remove('bg-accent-soft');
          if (item.dataset.notice) {
            delete item.dataset.notice;
            previousNotices = undefined;
          } else {
            item.dataset.seen = '1';
            delete item.dataset.readUrl;
            homeChat?.querySelector('[data-home-message="' + item.dataset.messageId + '"]')?.classList.remove('bg-accent-soft');
            previousAlerts = undefined;
          }
          updateBell();
        } catch (error) {
          // Keep the notification unread until the next successful request.
        } finally { delete item.dataset.reading; }
      }
      document.addEventListener('pointerover', acknowledge);
      document.addEventListener('focusin', acknowledge);
      function atBottom(list) {
        return list.scrollHeight - list.scrollTop - list.clientHeight < 12;
      }
      function updateHistory(list, html, forceScroll) {
        const follow = forceScroll || atBottom(list);
        const top = list.scrollTop;
        list.innerHTML = html;
        list.scrollTop = follow ? list.scrollHeight : top;
      }
      async function readVisibleMessages() {
        if (!chat || alerts.hidden || reading || stopped || document.hidden || !document.hasFocus()
            || activePanel || document.querySelector('dialog[open]')) return;
        const viewport = chat.getBoundingClientRect();
        const unread = alerts.querySelectorAll('[data-message-file="' + chat.dataset.file + '"]');
        const visible = Array.from(unread).find(item => {
          const message = chat.querySelector('[data-review-comment="' + item.dataset.messageId + '"]');
          if (!message) return false;
          const bounds = message.getBoundingClientRect();
          return bounds.top < Math.min(viewport.bottom, window.innerHeight)
            && bounds.bottom > Math.max(viewport.top, 0);
        });
        if (!visible) return;
        reading = true;
        try {
          const body = new FormData();
          body.set('through', visible.dataset.messageId);
          body.set('csrfmiddlewaretoken', document.querySelector('[name="csrfmiddlewaretoken"]').value);
          const response = await fetch(chat.dataset.readUrl, {method: 'POST', headers, body});
          if (!response.ok || response.redirected) return;
          const data = await response.json();
          readVersion++;
          data.read.forEach(id => alerts.querySelector('[data-message-id="' + id + '"]')?.remove());
          previousAlerts = undefined;
          updateBell();
        } catch (error) {
          // The unread alert stays until the next successful acknowledgement.
        } finally {
          reading = false;
        }
      }
      // Withdraw just the selected message. Keep drafts and open file forms intact.
      document.addEventListener('submit', async function (event) {
        const form = event.target.closest('[data-message-delete]');
        if (!form) return;
        event.preventDefault();
        const button = form.querySelector('button');
        button.disabled = true;
        try {
          const response = await fetch(form.action, {method: 'POST', headers, body: new FormData(form)});
          if (!response.ok || response.redirected || !(await response.json()).ok) throw new Error();
          form.closest('article').remove();
          refreshMessages(true);
        } catch (error) {
          button.disabled = false;
          button.textContent = 'Could not delete. Retry';
        }
      });
      async function refreshMessages(force = false) {
        if (document.hidden || polling || stopped || reading || sending) return;
        polling = true;
        const version = readVersion;
        const url = new URL(alerts.dataset.updatesUrl, location.origin);
        url.searchParams.set('viewer', alerts.dataset.viewer);
        if (chat || notes) url.searchParams.set('file', (chat || notes).dataset.file);
        if (payment) {
          url.searchParams.set('file', payment.dataset.paymentFile);
          url.searchParams.set('payment', '1');
        }
        if (chat) {
          const messages = chat.querySelectorAll('[data-review-comment]');
          url.searchParams.set('messages', messages.length);
          url.searchParams.set('last_message', force === true ? '-' : messages[messages.length - 1]?.dataset.reviewComment || '');
          url.searchParams.set('addressed', chat.querySelectorAll('[data-addressed]').length);
        }
        if (notes) {
          const items = notes.querySelectorAll('[data-internal-comment]');
          url.searchParams.set('notes', items.length);
          url.searchParams.set('last_note', force === true ? '-' : items[items.length - 1]?.dataset.internalComment || '');
        }
        try {
          const response = await fetch(url, {headers, cache: 'no-store'});
          if (response.redirected || response.status === 403 || response.status === 404) {
            stopped = true;
            alerts.replaceChildren();
            notices.replaceChildren();
            payment?.replaceChildren();
            updateHomeChat();
            updateBell();
            if (chat) chat.replaceChildren();
            if (notes) notes.replaceChildren();
            if (composer) composer.hidden = true;
            return;
          }
          if (!response.ok) return;
          const data = await response.json();
          if (version === readVersion && data.notices !== previousNotices
              && !notices.querySelector('[data-reading], :focus-within')) {
            previousNotices = data.notices;
            notices.innerHTML = data.notices;
            updateBell();
          }
          if (version === readVersion && data.alerts !== previousAlerts && !reading
              && !alerts.querySelector('[data-reading], [data-seen]:hover, [data-seen]:focus-within')
              && !homeChat?.matches(':focus-within')) {
            previousAlerts = data.alerts;
            alerts.innerHTML = data.alerts;
            updateHomeChat();
            updateBell();
          }
          if (payment && typeof data.payment === 'string' && payment.innerHTML !== data.payment) {
            payment.innerHTML = data.payment;
          }
          if (agentStatus && typeof data.payment_badge === 'string' && agentStatus.innerHTML !== data.payment_badge) {
            agentStatus.innerHTML = data.payment_badge;
          }
          if (data.messages && !sending && chat.querySelectorAll('[data-review-comment]').length
              === Number(url.searchParams.get('messages'))) updateHistory(chat, data.messages);
          if (data.notes && notes.querySelectorAll('[data-internal-comment]').length
              === Number(url.searchParams.get('notes'))) updateHistory(notes, data.notes);
          readVisibleMessages();
        } catch (error) {
          // A temporary connection issue should leave the current page usable.
        } finally {
          polling = false;
        }
      }
      if (composer) composer.addEventListener('submit', async function (event) {
        const field = composer.elements.comment;
        const button = composer.querySelector('button[type="submit"]');
        const error = composer.querySelector('[data-message-error]');
        error.hidden = true;
        if (!field.value.trim()) {
          event.preventDefault();
          error.textContent = 'Write a message before sending.';
          error.hidden = false;
          field.focus();
          return;
        }
        // Returning a file for corrections changes the rest of the page too.
        if (!sending && composer.elements.request_corrections?.checked) return;
        event.preventDefault();
        if (sending) return;
        sending = true;
        button.disabled = true;
        field.readOnly = true;
        try {
          const response = await fetch(composer.action, {method: 'POST', headers, body: new FormData(composer)});
          if (!response.ok || response.redirected) throw new Error();
          const data = await response.json();
          updateHistory(chat, data.messages, true);
          composer.reset();
          field.focus();
        } catch (err) {
          error.textContent = 'Could not confirm delivery. Check the conversation before sending again.';
          error.hidden = false;
        } finally {
          sending = false;
          button.disabled = false;
          field.readOnly = false;
        }
      });
      if (notes) notes.scrollTop = notes.scrollHeight;
      if (chat) {
        chat.scrollTop = chat.scrollHeight;
        alerts.addEventListener('click', function (event) {
          const item = event.target.closest('[data-message-file="' + chat.dataset.file + '"]');
          if (!item || event.ctrlKey || event.metaKey || event.shiftKey) return;
          const message = chat.querySelector('[data-review-comment="' + item.dataset.messageId + '"]');
          if (!message) return;
          event.preventDefault();
          closeSidePanels(false);
          chat.focus({preventScroll: true});
          message.scrollIntoView({block: 'center'});
          readVisibleMessages();
        });
        chat.addEventListener('scroll', readVisibleMessages, {passive: true});
        window.addEventListener('scroll', readVisibleMessages, {passive: true});
        window.requestAnimationFrame(readVisibleMessages);
      }
      bell.addEventListener('click', refreshMessages);
      document.addEventListener('visibilitychange', refreshMessages);
      window.addEventListener('focus', refreshMessages);
      window.setInterval(refreshMessages, chat || notes || queueBadges.length ? 8000 : 20000);
    }

    // Internal office conversation: post independently without saving the transaction form.
    document.querySelectorAll('[data-internal-comment-form]').forEach(function (form) {
      form.addEventListener('submit', function (event) {
        event.preventDefault();
        var textarea = form.querySelector('textarea[name="body"]');
        var errorBox = form.querySelector('[data-internal-comment-error]');
        var button = form.querySelector('button[type="submit"]');
        var label = button ? button.querySelector('[data-submit-label]') : null;
        if (!textarea || !textarea.value.trim()) {
          if (errorBox) { errorBox.textContent = 'Write a comment before posting.'; errorBox.hidden = false; }
          if (textarea) textarea.focus();
          if (button) { button.disabled = false; button.removeAttribute('aria-busy'); }
          if (label) label.textContent = 'Post';
          return;
        }
        if (errorBox) errorBox.hidden = true;
        if (button) { button.disabled = true; button.setAttribute('aria-busy', 'true'); }
        if (label) label.textContent = 'Posting…';
        fetch(form.action, {
          method: 'POST',
          body: new FormData(form),
          credentials: 'same-origin',
          headers: { 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json' },
        }).then(function (response) {
          return response.json().then(function (data) { return { ok: response.ok, data: data }; });
        }).then(function (result) {
          if (button) { button.disabled = false; button.removeAttribute('aria-busy'); }
          if (label) label.textContent = 'Post';
          if (!result.ok || !result.data.html) {
            if (errorBox) { errorBox.textContent = (result.data && result.data.error) || 'Comment could not be posted.'; errorBox.hidden = false; }
            return;
          }
          var panel = form.closest('[data-internal-notes]');
          var list = panel ? panel.querySelector('[data-internal-comment-list]') : null;
          if (list) {
            var empty = list.querySelector('[data-internal-empty]');
            if (empty) empty.remove();
            var holder = document.createElement('div');
            holder.innerHTML = result.data.html.trim();
            if (holder.firstElementChild && !list.querySelector('[data-internal-comment="' + result.data.comment.id + '"]')) {
              list.appendChild(holder.firstElementChild);
            }
            list.scrollTop = list.scrollHeight;
          }
          form.reset();
          textarea.focus();
        }).catch(function () {
          if (button) { button.disabled = false; button.removeAttribute('aria-busy'); }
          if (label) label.textContent = 'Post';
          if (errorBox) { errorBox.textContent = 'Comment could not be posted. Please try again.'; errorBox.hidden = false; }
        });
      });
    });

    // Performance graph point tooltips: delegated so asynchronous swaps keep working.
    function hideChartTooltips() {
      document.querySelectorAll('[data-chart-tooltip]').forEach(function (tip) {
        tip.hidden = true;
      });
    }
    function showChartPoint(point, clientX, clientY) {
      if (!point) return;
      var chart = point.closest('[data-performance-chart]');
      var tooltip = chart ? chart.querySelector('[data-chart-tooltip]') : null;
      if (!tooltip) return;
      document.querySelectorAll('[data-chart-tooltip]').forEach(function (tip) {
        if (tip !== tooltip) tip.hidden = true;
      });
      tooltip.textContent = (point.getAttribute('data-chart-label') || '')
        + ': ' + (point.getAttribute('data-chart-value') || '');
      tooltip.hidden = false;
      var rect = chart.getBoundingClientRect();
      var tipRect = tooltip.getBoundingClientRect();
      var left = clientX - rect.left - tipRect.width / 2;
      left = Math.max(4, Math.min(left, rect.width - tipRect.width - 4));
      var top = clientY - rect.top - tipRect.height - 12;
      if (top < 0) top = clientY - rect.top + 16;
      tooltip.style.left = left + 'px';
      tooltip.style.top = top + 'px';
    }
    document.addEventListener('pointermove', function (event) {
      var point = event.target.closest && event.target.closest('[data-chart-point]');
      if (point) {
        showChartPoint(point, event.clientX, event.clientY);
        return;
      }
      var chart = event.target.closest && event.target.closest('[data-performance-chart]');
      if (!chart) hideChartTooltips();
    });
    document.addEventListener('click', function (event) {
      var point = event.target.closest && event.target.closest('[data-chart-point]');
      if (point) showChartPoint(point, event.clientX, event.clientY);
    });
    document.addEventListener('focusin', function (event) {
      var point = event.target.closest && event.target.closest('[data-chart-point]');
      if (!point) return;
      var box = point.getBoundingClientRect();
      showChartPoint(point, box.left + box.width / 2, box.top);
    });
    document.addEventListener('focusout', function (event) {
      if (event.target.closest && event.target.closest('[data-chart-point]')) hideChartTooltips();
    });
    document.addEventListener('pointerdown', function (event) {
      if (!event.target.closest || !event.target.closest('[data-chart-point]')) hideChartTooltips();
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') hideChartTooltips();
    });

    // Asynchronous agent performance graph. Only the performance component is
    // replaced; the rest of the dashboard and scroll position stay untouched.
    var performanceRoot = document.getElementById('agent-performance');
    if (performanceRoot) {
      var performanceAbort = null;
      var performanceSequence = 0;
      function performanceSection() {
        return performanceRoot.querySelector('#sales-volume');
      }
      function performanceState() {
        var section = performanceSection();
        if (!section) return { metric: 'sales_volume', range: 'month', compare: false };
        return {
          metric: section.getAttribute('data-metric') || 'sales_volume',
          range: section.getAttribute('data-range') || 'month',
          compare: section.getAttribute('data-compare') === '1'
        };
      }
      function performanceUrl(metric, range, compare) {
        var base = performanceRoot.getAttribute('data-performance-url') || '/my-home/performance/';
        var params = new URLSearchParams();
        params.set('metric', metric || 'sales_volume');
        params.set('range', range || 'month');
        if (compare) params.set('compare', '1');
        return base + '?' + params.toString();
      }
      function setPerformanceLoading(loading) {
        performanceRoot.classList.toggle('is-loading', loading);
        performanceRoot.setAttribute('aria-busy', loading ? 'true' : 'false');
        var indicator = performanceRoot.querySelector('[data-performance-loading]');
        if (indicator) indicator.hidden = !loading;
      }
      function setPerformanceError(message) {
        var box = performanceRoot.querySelector('[data-performance-error]');
        if (!box) return;
        box.textContent = message || '';
        box.hidden = !message;
      }
      function loadPerformance(metric, range, compare) {
        var sequence = ++performanceSequence;
        if (performanceAbort) performanceAbort.abort();
        var controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
        performanceAbort = controller;
        var insights = performanceRoot.querySelector('[data-performance-insights]');
        var insightsOpen = !!(insights && insights.open);
        setPerformanceError('');
        setPerformanceLoading(true);
        hideChartTooltips();
        var options = {
          credentials: 'same-origin',
          headers: { 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'text/html' }
        };
        if (controller) options.signal = controller.signal;
        fetch(performanceUrl(metric, range, compare), options)
          .then(function (response) {
            if (response.redirected && /(?:admin|agent)-login/.test(response.url)) {
              window.location.href = response.url;
              return null;
            }
            if (!response.ok) throw new Error('Request failed');
            var contentType = response.headers.get('content-type') || '';
            if (contentType.indexOf('text/html') === -1) throw new Error('Unexpected response');
            return response.text();
          })
          .then(function (html) {
            if (html === null || sequence !== performanceSequence) return;
            if (html.indexOf('id="sales-volume"') === -1) throw new Error('Unexpected response');
            var scrollX = window.scrollX;
            var scrollY = window.scrollY;
            performanceRoot.innerHTML = html;
            if (insightsOpen) {
              var newInsights = performanceRoot.querySelector('[data-performance-insights]');
              if (newInsights) newInsights.open = true;
            }
            hideChartTooltips();
            setPerformanceLoading(false);
            var newSection = performanceSection();
            if (newSection) {
              var state = {
                metric: newSection.getAttribute('data-metric') || metric,
                range: newSection.getAttribute('data-range') || range,
                compare: newSection.getAttribute('data-compare') === '1'
              };
              try {
                var params = new URLSearchParams();
                params.set('metric', state.metric);
                params.set('range', state.range);
                if (state.compare) params.set('compare', '1');
                window.history.replaceState(null, '', window.location.pathname + '?' + params.toString());
              } catch (error) { /* ignore */ }
            }
            window.scrollTo(scrollX, scrollY);
          })
          .catch(function (error) {
            if (error && error.name === 'AbortError') return;
            if (sequence !== performanceSequence) return;
            setPerformanceLoading(false);
            setPerformanceError('Could not update the graph. Please try again.');
          });
      }
      document.addEventListener('click', function (event) {
        if (event.defaultPrevented || event.button !== 0) return;
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        var link = event.target.closest && event.target.closest('a[data-performance-link]');
        if (!link) return;
        event.preventDefault();
        var state = performanceState();
        var href = link.getAttribute('href') || '';
        var parsed;
        try { parsed = new URL(href, window.location.origin); } catch (error) { return; }
        var metric = link.getAttribute('data-performance-metric')
          || parsed.searchParams.get('metric') || state.metric;
        var range;
        var compare;
        if (link.hasAttribute('data-performance-metric')) {
          range = state.range;
          compare = state.compare;
        } else {
          range = parsed.searchParams.get('range') || state.range;
          compare = parsed.searchParams.get('compare') === '1';
        }
        loadPerformance(metric, range, compare);
      });
      document.addEventListener('submit', function (event) {
        var form = event.target.closest && event.target.closest('form[data-performance-form]');
        if (!form || !performanceRoot.contains(form)) return;
        event.preventDefault();
        var data = new FormData(form);
        loadPerformance(
          data.get('metric') || 'sales_volume',
          data.get('range') || performanceState().range,
          data.get('compare') === '1'
        );
      });
      document.addEventListener('change', function (event) {
        var select = event.target.closest && event.target.closest('select[data-performance-control]');
        if (!select || !performanceRoot.contains(select)) return;
        var form = select.closest('form');
        var state = performanceState();
        var data = form ? new FormData(form) : null;
        loadPerformance(
          select.value || 'sales_volume',
          (data && data.get('range')) || state.range,
          data ? data.get('compare') === '1' : state.compare
        );
      });
    }

    // Quick Change Status dialog: updates the current listing row in place
    // without a full page refresh or navigation.
    var quickStatusDialog = document.getElementById('quick-status-dialog');
    var quickStatusForm = quickStatusDialog
      ? quickStatusDialog.querySelector('[data-quick-status-form]') : null;
    var quickStatusSelect = quickStatusDialog
      ? quickStatusDialog.querySelector('select[name="status"]') : null;
    var quickStatusError = quickStatusDialog
      ? quickStatusDialog.querySelector('[data-quick-status-error]') : null;
    var quickStatusSave = quickStatusDialog
      ? quickStatusDialog.querySelector('[data-quick-status-save]') : null;
    var quickStatusSaveLabel = quickStatusSave
      ? quickStatusSave.querySelector('[data-quick-status-save-label]') : null;
    var quickStatusSubmitting = false;
    var quickStatusController = null;

    function setQuickStatusError(message) {
      if (!quickStatusError) return;
      quickStatusError.textContent = message || '';
      quickStatusError.hidden = !message;
    }
    function resetQuickStatusSave() {
      quickStatusSubmitting = false;
      if (quickStatusSave) {
        quickStatusSave.disabled = false;
        quickStatusSave.removeAttribute('aria-busy');
      }
      if (quickStatusSaveLabel) quickStatusSaveLabel.textContent = 'Save';
    }
    function updateListingAfterRowRemoval(removedFiles) {
      var results = document.getElementById('results');
      if (!results) return;
      var remaining = results.querySelectorAll('tr[data-file-row]').length;
      var pagination = results.querySelector('nav[aria-label="Pagination"]');
      if (pagination) {
        var summary = pagination.querySelector('p');
        if (summary) {
          var match = (summary.textContent || '').match(/Showing\s+(\d+)[–-](\d+)\s+of\s+(\d+)/);
          if (match) {
            var start = parseInt(match[1], 10);
            var newTotal = Math.max(0, parseInt(match[3], 10) - removedFiles);
            var newEnd = Math.min(newTotal, start + Math.max(0, remaining - 1));
            if (remaining > 0 && newTotal > 0) {
              summary.textContent = 'Showing ' + start + '–' + newEnd + ' of ' + newTotal;
            }
          }
        }
        if (remaining === 0) pagination.hidden = true;
      }
      if (remaining === 0) {
        var desktopListing = results.querySelector('[data-file-listing]');
        if (desktopListing) desktopListing.hidden = true;
        var mobileListing = results.querySelector('[data-mobile-listing]');
        if (mobileListing) mobileListing.hidden = true;
        var emptyState = results.querySelector('[data-listing-empty]');
        if (emptyState) emptyState.hidden = false;
      }
    }
    function updateRowsAfterStatusChange(data) {
      if (!data || !data.file_id) return;
      var results = document.getElementById('results') || document;
      var fileId = String(data.file_id);
      var rows = Array.prototype.slice.call(
        results.querySelectorAll('[data-file-row]')
      ).filter(function (row) {
        return row.getAttribute('data-file-pk') === fileId;
      });
      var statusFilter = document.getElementById('status-filter');
      var activeStatusFilter = statusFilter ? statusFilter.value : '';
      var removeRow = !!(activeStatusFilter && activeStatusFilter !== data.status);
      rows.forEach(function (row) {
        row.setAttribute('data-file-status', data.status || '');
        if (data.status_badge_html) {
          row.querySelectorAll('[data-file-status-badge]').forEach(function (badge) {
            badge.innerHTML = data.status_badge_html;
          });
        }
        row.querySelectorAll('[data-quick-status-trigger]').forEach(function (trigger) {
          trigger.setAttribute('data-current-status', data.status || '');
          trigger.setAttribute('data-current-status-label', data.status_label || '');
        });
        if (typeof data.can_finalize !== 'undefined') {
          row.querySelectorAll('[data-row-action="finalize"]').forEach(function (form) {
            form.hidden = !data.can_finalize;
          });
        }
      });
      if (removeRow && rows.length) {
        rows.forEach(function (row) {
          if (row.parentElement) row.parentElement.removeChild(row);
        });
        updateListingAfterRowRemoval(1);
      }
    }
    if (quickStatusDialog) {
      quickStatusDialog.addEventListener('close', function () {
        if (quickStatusController) {
          quickStatusController.abort();
          quickStatusController = null;
        }
        resetQuickStatusSave();
        setQuickStatusError('');
      });
    }
    document.addEventListener('click', function (event) {
      var trigger = event.target.closest && event.target.closest('[data-quick-status-trigger]');
      if (!trigger) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      if (!quickStatusDialog || !quickStatusForm || !quickStatusSelect) return;
      event.preventDefault();
      event.stopPropagation();
      var details = trigger.closest('details[data-row-actions]');
      if (details) closeRowActionMenu(details, false);
      var address = trigger.getAttribute('data-file-address') || '';
      var fileNumber = trigger.getAttribute('data-file-number') || '';
      var addressNode = quickStatusDialog.querySelector('[data-quick-status-address]');
      if (addressNode) addressNode.textContent = address;
      var numberNode = quickStatusDialog.querySelector('[data-quick-status-file-number]');
      if (numberNode) {
        numberNode.textContent = fileNumber ? 'File #' + fileNumber : '';
        numberNode.hidden = !fileNumber;
      }
      quickStatusSelect.value = trigger.getAttribute('data-current-status') || '';
      quickStatusForm.setAttribute('action', trigger.getAttribute('data-status-url') || '');
      quickStatusForm.setAttribute('data-status-url', trigger.getAttribute('data-status-url') || '');
      setQuickStatusError('');
      resetQuickStatusSave();
      openDialog(quickStatusDialog);
    });
    if (quickStatusForm) {
      quickStatusForm.addEventListener('submit', function (event) {
        event.preventDefault();
        if (quickStatusSubmitting) return;
        var statusUrl = quickStatusForm.getAttribute('data-status-url')
          || quickStatusForm.getAttribute('action');
        if (!statusUrl) return;
        setQuickStatusError('');
        quickStatusSubmitting = true;
        if (quickStatusSave) {
          quickStatusSave.disabled = true;
          quickStatusSave.setAttribute('aria-busy', 'true');
        }
        if (quickStatusSaveLabel) quickStatusSaveLabel.textContent = 'Saving…';
        var controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
        quickStatusController = controller;
        var options = {
          method: 'POST',
          body: new FormData(quickStatusForm),
          credentials: 'same-origin',
          headers: {
            'X-Requested-With': 'XMLHttpRequest',
            'Accept': 'application/json'
          }
        };
        if (controller) options.signal = controller.signal;
        fetch(statusUrl, options)
          .then(function (response) {
            return response.json().catch(function () {
              return { ok: false, error: 'The status could not be updated. Please refresh and try again.' };
            }).then(function (data) {
              return { response: response, data: data };
            });
          })
          .then(function (result) {
            var response = result.response;
            var data = result.data;
            if (!response.ok || !data.ok) {
              resetQuickStatusSave();
              setQuickStatusError(data.error || 'The status could not be updated. Please try again.');
              if (quickStatusSelect) quickStatusSelect.focus();
              return;
            }
            resetQuickStatusSave();
            quickStatusController = null;
            updateRowsAfterStatusChange(data);
            closeDialog(quickStatusDialog);
            showToast(data.message || 'Status updated.', 'success');
          })
          .catch(function (error) {
            if (error && error.name === 'AbortError') return;
            resetQuickStatusSave();
            setQuickStatusError('The status could not be updated. Check your connection and try again.');
          });
      });
    }

    window.AppUI = {
      toast: showToast,
      openDialog: openDialog,
      closeDialog: closeDialog,
      clearUnsaved: clearUnsavedChanges,
    };
  });
})();
