(() => {
  const picker = document.querySelector('#qkey');
  picker.addEventListener('change', () => picker.form.requestSubmit());
  const dialog = document.querySelector('#module-help-dialog');
  const help = document.querySelector('#module-help-button');
  if (dialog.showModal) {
    help.hidden = false;
    help.addEventListener('click', () => dialog.showModal());
    dialog.addEventListener('close', () => help.focus());
  }

  const form = document.querySelector('#filters');
  if (form.dataset.queryUrl) {
    window.history.replaceState(null, document.title, form.dataset.queryUrl);
  }

  // Browsers omit unchecked boxes. These plugins interpret a missing value as
  // their initial default, so send a deliberate "off" for previews and exports.
  const defaultOn = new Set([
    'async_search', 'exclude_retweets', 'fast_update', 'include_candidate', 'include_cdx',
    'include_comments', 'include_lobbying', 'include_status_rows', 'only_flagged',
    'platform_facebook', 'platform_instagram', 'political_only'
  ]);
  form.addEventListener('formdata', ({formData}) => {
    for (const field of form.querySelectorAll('input[type=checkbox]:enabled:not(:checked)')) {
      if (defaultOn.has(field.name) && !formData.has(field.name)) formData.set(field.name, '0');
    }
  });

  // Older plugin renderers place the label directly before its control.
  form.querySelectorAll('.fields label:not([for])').forEach((label, index) => {
    const control = label.nextElementSibling;
    if (control?.matches('input, select, textarea') && !label.querySelector('input, select, textarea')) {
      if (!control.id) control.id = 'query-field-' + index;
      label.htmlFor = control.id;
    }
  });

  // Keep the same submitted fields, defaults and native validation when collapsed.
  const secondary = new Set([
    'delay', 'max_terms', 'include_status_rows', 'custom_flag_terms', 'scroll_pause_seconds',
    'behavior_timeout_seconds', 'time_limit_seconds', 'page_limit', 'size_limit_mb',
    'save_final_screenshot', 'extract_final_text', 'retain_working_files', 'fail_on_content_check'
  ]);
  const advanced = [...form.querySelectorAll('.fields > .grid > .row')].filter(row => {
    const fields = [...row.querySelectorAll('[name]')];
    return fields.length && fields.every(field => secondary.has(field.name));
  });
  if (advanced.length) {
    const panel = document.createElement('details');
    panel.className = 'advanced';
    const summary = document.createElement('summary');
    summary.textContent = 'Advanced options';
    const grid = document.createElement('div');
    grid.className = 'grid';
    grid.append(...advanced);
    panel.append(summary, grid);
    panel.addEventListener('invalid', () => { panel.open = true; }, true);
    form.querySelector('.fields').append(panel);
  }

  for (const target of document.querySelectorAll('#filters, #archive-plan-results form')) {
    const progress = target.querySelector('.running-msg');
    target.addEventListener('submit', event => {
      if (target.hasAttribute('aria-busy')) {
        event.preventDefault();
        return;
      }
      if (event.submitter?.hasAttribute('formaction')) return;
      target.setAttribute('aria-busy', 'true');
      if (progress) progress.hidden = false;
    });
    window.addEventListener('pageshow', () => {
      target.removeAttribute('aria-busy');
      if (progress) progress.hidden = true;
    });
  }

  const output = document.querySelector('.results[data-submitted], .err[role=alert]');
  if (output) {
    output.focus({preventScroll: true});
    output.scrollIntoView({block: 'start'});
  }
})();
