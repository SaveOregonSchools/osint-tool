(() => {
  // Browsers can restore an old document after sign-out. Hide the stored
  // workspace and request a fresh authorization check on a safe GET route.
  const restore = document.body.dataset.restoreUrl;
  if (restore) {
    window.addEventListener('pagehide', event => {
      if (event.persisted) document.body.hidden = true;
    });
    window.addEventListener('pageshow', event => {
      if (event.persisted) window.location.replace(restore);
    });
  }

  const menu = document.querySelector('.user-menu');
  if (menu) {
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && menu.open) {
        menu.open = false;
        menu.querySelector('summary').focus();
      }
    });
    document.addEventListener('click', event => {
      if (!menu.contains(event.target)) menu.open = false;
    });
    menu.addEventListener('focusout', event => {
      if (event.relatedTarget && !menu.contains(event.relatedTarget)) menu.open = false;
    });
  }

  // The inspector and archive plugins render their own detail tables.
  const details = document.querySelector('.results .results');
  const table = details?.querySelector('table');
  const detailFilter = document.getElementById('filter-detail-table');
  if (table && detailFilter) {
    details.classList.add('result-grid');
    details.tabIndex = 0;
    details.setAttribute('role', 'region');
    details.setAttribute('aria-label', 'Detailed results');
    table.id = 'detail-table';
    details.before(detailFilter.parentElement);
  }
  for (const filter of document.querySelectorAll('.row-filter')) {
    const input = filter.querySelector('input');
    const table = document.getElementById(input.getAttribute('aria-controls'));
    if (!table?.tBodies.length) continue;
    const rows = [...table.tBodies[0].rows];
    const update = () => {
      const query = input.value.trim().toLowerCase();
      const words = query.split(/\s+/);
      let visible = 0;
      for (const row of rows) {
        const text = query && row.textContent.toLowerCase();
        row.hidden = !!query && !words.every(word => text.includes(word));
        if (!row.hidden) visible++;
      }
      filter.querySelector('[role=status]').textContent = visible + ' of ' + rows.length;
    };
    input.addEventListener('input', update);
    window.addEventListener('pageshow', update);
    filter.hidden = false;
    update();
  }

  const controls = document.querySelector('[data-refresh-ms]');
  if (controls) {
    setInterval(() => {
      if (!document.hidden && !document.querySelector('.row-filter input')?.value &&
          !document.querySelector('details[open], .job-controls:focus-within, .row-filter:focus-within')) {
        window.location.reload();
      }
    }, Number(controls.dataset.refreshMs));
  }
})();
