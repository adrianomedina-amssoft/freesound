(() => {
  const artist = document.getElementById('vs-artist-filter');
  artist?.addEventListener('change', () => artist.form.requestSubmit());
})();
