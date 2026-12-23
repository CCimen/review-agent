document.querySelector('.site-search kbd').textContent =
  navigator.platform.startsWith('Mac') ? '⌘ K' : 'Ctrl K';

const root = document.documentElement;
const toggle = document.getElementById('theme-toggle');
toggle.hidden = false;
toggle.ariaPressed = String(root.dataset.theme === 'dark');
toggle.addEventListener('click', () => {
  const dark = root.dataset.theme !== 'dark';
  root.dataset.theme = dark ? 'dark' : 'light';
  toggle.ariaPressed = String(dark);
  try {
    localStorage.setItem('theme', root.dataset.theme);
  } catch {
    // Browsers can disable storage. Keep the choice for this page.
  }
});

// A native popover is non-modal. Keep keyboard focus visible when Tab leaves it.
const menu = document.getElementById('mobile-menu');
menu.addEventListener('focusout', event => {
  if (event.relatedTarget && !menu.contains(event.relatedTarget)) menu.hidePopover();
});

const narrow = matchMedia('(max-width: 996px)');
const contents = document.querySelector('.toc');
if (contents) {
  contents.open = !narrow.matches;
  narrow.addEventListener('change', () => { contents.open = !narrow.matches; });
  contents.addEventListener('click', event => {
    if (narrow.matches && event.target.closest('a')) contents.open = false;
  });

  // Read positions once scrolling settles, including after following a deep link.
  const links = [...contents.querySelectorAll('a')];
  const markSection = () => {
    const top = parseFloat(getComputedStyle(root).scrollPaddingTop) + 1;
    const atEnd = Math.ceil(window.scrollY + innerHeight) >= root.scrollHeight;
    const active = atEnd ? links.at(-1) : links.findLast(link =>
      document.getElementById(link.getAttribute('href').slice(1)).getBoundingClientRect().top <= top);
    contents.querySelector('[aria-current]')?.removeAttribute('aria-current');
    active?.setAttribute('aria-current', 'location');
    if (active && contents.open && !narrow.matches && !contents.matches(':focus-within')) {
      contents.scrollTop = active.offsetTop - contents.clientHeight / 2;
    }
  };
  window.addEventListener('pageshow', markSection);
  document.addEventListener('scrollend', markSection);
}
