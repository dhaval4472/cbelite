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

    // Simple confirmation for destructive administrator actions.
    document.querySelectorAll('[data-confirm]').forEach(function (control) {
      control.addEventListener('click', function (event) {
        if (!window.confirm(control.getAttribute('data-confirm'))) event.preventDefault();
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

    var sourceSelect = document.querySelector('[data-contact-source]');
    if (sourceSelect) {
      var detailFields = [
        'first_name', 'last_name', 'company', 'address', 'city', 'country',
        'province', 'postal_code', 'phone', 'mobile', 'email'
      ];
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
    }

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

    // Trust entries: a deposit date confirms the cheque, so the Deposited box
    // follows it. The server applies the same rule, so the box is only a
    // visible confirmation of what is saved.
    document.querySelectorAll('[data-trust-deposit-form]').forEach(function (form) {
      var dateDeposited = form.querySelector('[data-trust-date-deposited]');
      var deposited = form.querySelector('[data-trust-deposited]');
      if (!dateDeposited || !deposited) return;
      function syncDeposited() {
        if (dateDeposited.value) {
          deposited.checked = true;
        }
      }
      dateDeposited.addEventListener('change', syncDeposited);
      dateDeposited.addEventListener('input', syncDeposited);
      syncDeposited();
    });

    // Unsaved-change tracking with one warning per page.
    var hasUnsavedChanges = false;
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
      form.addEventListener('submit', function () { hasUnsavedChanges = false; });
    });
    window.addEventListener('beforeunload', function (event) {
      if (!hasUnsavedChanges) return;
      event.preventDefault();
      event.returnValue = '';
    });

    // Submitting state that preserves leading icons and explicit label spans.
    document.querySelectorAll('[data-submit-button]').forEach(function (button) {
      var form = button.closest('form');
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
    var toastTimer = null;
    function showToast(message) {
      if (!toast) return;
      if (toastMessage) toastMessage.textContent = message;
      toast.hidden = false;
      clearTimeout(toastTimer);
      toastTimer = setTimeout(function () { toast.hidden = true; }, 5000);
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
  });
})();
