// window.reveal(n): show every [data-r] <= n (the recorder calls it when a narration line starts).
window.reveal = n => {
  document.querySelectorAll('[data-r]').forEach(e => e.classList.toggle('on', +e.dataset.r <= n));
};
// ?r=N shows a state directly (for checking a card by hand).
const r = new URLSearchParams(location.search).get('r');
if (r !== null) window.addEventListener('DOMContentLoaded', () => window.reveal(+r));
// A card opened in a smaller viewport (a footage scene's page) scales itself to fill it.
window.addEventListener('DOMContentLoaded', () => {
  const k = innerWidth / 1920;
  if (Math.abs(k - 1) > 0.01) Object.assign(document.body.style, { transform: `scale(${k})`, transformOrigin: '0 0' });
});
