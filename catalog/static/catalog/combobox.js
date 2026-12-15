/* Turns each .combo text field into a dropdown that narrows while typing.

   Options are groups [{name, options: [text, ...]}], read from the page
   (data-options-id) or fetched on first use (data-options-url). A field with
   data-keyword-name also accepts text that was not picked: it is then
   submitted under that name instead of data-picked-name. A field without one
   only accepts an option: leaving it takes the highlighted one, or
   returns to the last valid value when nothing matches. */
(function () {
  function loadGroups(combo) {
    if (combo.dataset.optionsId) {
      var element = document.getElementById(combo.dataset.optionsId);
      return Promise.resolve(JSON.parse(element.textContent));
    }
    return fetch(combo.dataset.optionsUrl).then(function (response) {
      if (!response.ok) throw new Error('options: HTTP ' + response.status);
      return response.json();
    });
  }

  function contains(text, typed) {
    return text.toLowerCase().indexOf(typed.toLowerCase()) !== -1;
  }

  function startsWith(text, typed) {
    return text.toLowerCase().indexOf(typed.toLowerCase()) === 0;
  }

  // Text found in no option may name a group ("cell lines"): list all of it.
  // Options go first, or a "t" would list every tissue instead of Testes.
  function narrowGroups(groups, typed) {
    var narrowed = groups.map(function (group) {
      return {
        name: group.name,
        options: group.options.filter(function (option) {
          return contains(option, typed);
        }).sort(function (a, b) {
          return startsWith(b, typed) - startsWith(a, typed);
        })
      };
    }).filter(function (group) { return group.options.length; });
    return narrowed.length ? narrowed : groups.filter(function (group) {
      return contains(group.name, typed);
    });
  }

  function setUpCombobox(combo, index) {
    var input = combo.querySelector('input');
    var acceptsKeyword = Boolean(input.dataset.keywordName);
    var openButton = document.createElement('button');
    var list = document.createElement('ul');
    var groupsPromise = null;
    var typed = '';
    var lastValid = input.value;
    var active = -1;

    list.id = 'combo-list-' + index;
    list.hidden = true;
    list.setAttribute('role', 'listbox');
    list.setAttribute('aria-label', input.getAttribute('aria-label'));
    openButton.type = 'button';
    openButton.tabIndex = -1;
    openButton.title = 'Show list';
    openButton.setAttribute('aria-label',
                            'Show list: ' + input.getAttribute('aria-label'));
    combo.appendChild(openButton);
    combo.appendChild(list);
    input.setAttribute('role', 'combobox');
    input.setAttribute('aria-autocomplete', 'list');
    input.setAttribute('aria-controls', list.id);
    input.setAttribute('aria-expanded', 'false');

    function rows() { return list.querySelectorAll('[role=option]'); }

    function setActive(position) {
      var all = rows();
      if (all[active]) all[active].classList.remove('active');
      active = all.length ? Math.max(0, Math.min(position, all.length - 1)) : -1;
      if (active < 0) { input.removeAttribute('aria-activedescendant'); return; }
      all[active].classList.add('active');
      all[active].scrollIntoView({ block: 'nearest' });
      input.setAttribute('aria-activedescendant', all[active].id);
    }

    function addRow(role, text) {
      var row = document.createElement('li');
      row.setAttribute('role', role);
      row.textContent = text;
      list.appendChild(row);
      return row;
    }

    function addOption(text, value, isKeyword) {
      var row = addRow('option', text);
      row.id = list.id + '-' + rows().length;
      row.dataset.value = value;
      if (isKeyword) row.dataset.keyword = 'true';
      row.setAttribute('aria-selected',
                       String(!isKeyword && value === lastValid));
    }

    function render(groups) {
      list.textContent = '';
      active = -1;
      if (typed && acceptsKeyword) {
        addOption(combo.dataset.keywordLabel + ' "' + typed + '"', typed, true);
      }
      if (!typed) addOption(input.placeholder, '', false);
      narrowGroups(groups, typed).forEach(function (group) {
        if (group.name) addRow('presentation', group.name);
        group.options.forEach(function (option) {
          addOption(option, option, false);
        });
      });
      if (!rows().length) addRow('presentation', 'No match');
    }

    function open() {
      if (!groupsPromise) groupsPromise = loadGroups(combo);
      groupsPromise.then(function (groups) {
        if (document.activeElement !== input) return;
        render(groups);
        list.hidden = false;
        input.setAttribute('aria-expanded', 'true');
        var selected = Array.prototype.findIndex.call(rows(), function (row) {
          return row.getAttribute('aria-selected') === 'true';
        });
        setActive(typed ? 0 : selected);
      }).catch(function () { groupsPromise = null; });
    }

    function close() {
      list.hidden = true;
      input.setAttribute('aria-expanded', 'false');
      input.removeAttribute('aria-activedescendant');
    }

    function accept(value, isKeyword) {
      input.value = value;
      input.name = isKeyword ? input.dataset.keywordName
                             : input.dataset.pickedName;
      lastValid = value;
      typed = '';
      close();
    }

    input.addEventListener('focus', function () { input.select(); });
    function openWholeList() {
      typed = '';
      open();
    }

    input.addEventListener('click', function () {
      input.inputMode = 'text';
      if (list.hidden) openWholeList();
    });
    openButton.addEventListener('click', function () {
      if (!list.hidden) { close(); return; }
      // Browsing the list on a phone must not raise the keyboard over it.
      input.inputMode = 'none';
      input.focus();
      openWholeList();
    });
    input.addEventListener('input', function () {
      typed = input.value.trim();
      if (acceptsKeyword) input.name = input.dataset.keywordName;
      open();
    });
    input.addEventListener('keydown', function (event) {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        if (list.hidden) { open(); return; }
        setActive(active + (event.key === 'ArrowDown' ? 1 : -1));
      } else if (event.key === 'Escape' && !list.hidden) {
        event.preventDefault();
        close();
      } else if (event.key === 'Enter' && !list.hidden && rows()[active]) {
        var row = rows()[active];
        // Enter on the keyword row searches at once, like any text field.
        if (!row.dataset.keyword) event.preventDefault();
        accept(row.dataset.value, Boolean(row.dataset.keyword));
      }
    });
    input.addEventListener('blur', function () {
      if (input.value !== lastValid) {
        if (acceptsKeyword || !input.value) {
          accept(input.value.trim(), acceptsKeyword);
        } else {
          var highlighted = list.hidden ? null : rows()[active];
          accept(highlighted ? highlighted.dataset.value : lastValid, false);
        }
      }
      close();
    });
    // mousedown would blur the field before the click arrives.
    [list, openButton].forEach(function (element) {
      element.addEventListener('mousedown', function (event) {
        event.preventDefault();
      });
    });
    list.addEventListener('click', function (event) {
      var row = event.target.closest('[role=option]');
      if (row) accept(row.dataset.value, Boolean(row.dataset.keyword));
    });
  }

  document.querySelectorAll('.combo').forEach(setUpCombobox);
})();
