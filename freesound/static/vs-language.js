document.querySelectorAll('.vs-language-form').forEach((form) => {
  form.addEventListener('click', (event) => event.stopPropagation());
  form.addEventListener('submit', () => {
    form.elements.next.value = location.pathname + location.search + location.hash;
  });
  form.elements.language.addEventListener('change', () => form.requestSubmit());
});
