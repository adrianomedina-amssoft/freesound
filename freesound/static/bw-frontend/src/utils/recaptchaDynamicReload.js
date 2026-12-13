const addRecaptchaScriptTagToMainHead = element => {
  const file = element.querySelector('script[src*="/recaptcha/api.js"]')?.src;
  if (file) {
    var fileref = document.createElement('script');
    fileref.setAttribute('type', 'text/javascript');
    fileref.setAttribute('src', file);
    document.getElementsByTagName('head').item(0).appendChild(fileref);
  }
};

export { addRecaptchaScriptTagToMainHead };
