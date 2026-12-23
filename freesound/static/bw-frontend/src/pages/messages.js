import { wrapInDiv } from '../utils/wrap';

const translate = window.gettext || (message => message);
const checkboxSelectAllElement = document.getElementById('selectAll');
const messageCheckboxes = [...document.getElementsByClassName('message-checkbox')];
const actionsMenu = document.getElementsByClassName('actions-menu')[0];
const messageActionButtons = [...document.getElementsByClassName('message-action')];
const LastMessageElement = document.getElementById('message-last');
const usernameToFormField = document.getElementById('username-to-field');

if (LastMessageElement) {
  LastMessageElement.focus();
}

const handleAllCheckboxes = () => {
  const allCheckboxes = [...document.getElementsByClassName('message-checkbox')];

  allCheckboxes.forEach(checkboxElement => {
    checkboxElement.checked = checkboxSelectAllElement.checked;
    handleActions(checkboxSelectAllElement.checked);
  });
};

const handleMessageCheckboxes = () => {
  let isAnyCheckboxChecked = false;

  messageCheckboxes.forEach(checkbox => {
    if (checkbox.checked) {
      isAnyCheckboxChecked = true;
    }
  });

  handleActions(isAnyCheckboxChecked);
};

const handleActions = show => {
  actionsMenu.style.display = show ? 'inline' : 'none';
};

const getMessageIDsOfCheckedMessages = () => {
  let messageIDs = [];
  messageCheckboxes.forEach(checkbox => {
    if (checkbox.checked) {
      const messageID = checkbox.id.replace('message', '');
      messageIDs.push(messageID);
    }
  });
  return messageIDs;
};

const applyActionToMessages = (actionType, messageIDs) => {
  const formElement = document.getElementById('message-action-form');
  document.getElementById('message_ids').value = messageIDs.join(',');
  document.getElementById('action_choice').value = actionType;
  formElement.submit();
};

// Bind actions message list actions

if (checkboxSelectAllElement !== null) {
  checkboxSelectAllElement.addEventListener('change', handleAllCheckboxes);
}

messageCheckboxes.forEach(checkbox =>
  checkbox.addEventListener('change', () => handleMessageCheckboxes(checkbox))
);

if (actionsMenu !== undefined) {
  [...actionsMenu
    .getElementsByClassName('bw-nav__action')]
    .forEach(actionElement =>
      actionElement.addEventListener('click', () =>
        applyActionToMessages(
          actionElement.dataset.actionValue,
          getMessageIDsOfCheckedMessages()
        )
      )
    );
}

messageActionButtons.forEach(actionElement =>
  actionElement.addEventListener('click', () =>
    applyActionToMessages(actionElement.dataset.actionValue, [
      actionElement.parentNode.dataset.messageId,
    ])
  )
);

// Username check that username is valid
const usernameWarningElementId = 'dynamicUsernameInvalidWarning';

const returnUsernameWarningElement = () => {
  const warning = translate('We are sorry, but this username does not exist...');
  return [...usernameToFormField.closest('form').querySelectorAll('.errorlist li')]
    .find(element => element.textContent.trim() === warning) || null;
};

const notifyUsernameInvalidWarning = () => {
  // Add dynamic warning to tell users the username is not valid
  if (
    document.getElementById(usernameWarningElementId) === null &&
    returnUsernameWarningElement() === null
  ) {
    const ulElement = document.createElement('ul');
    ulElement.id = usernameWarningElementId;
    ulElement.setAttribute('role', 'status');
    ulElement.classList.add('errorlist');
    const liElement = document.createElement('li');
    liElement.textContent = translate('We are sorry, but this username does not exist...');
    ulElement.appendChild(liElement);
    usernameToFormField.parentNode.parentNode.insertBefore(
      ulElement,
      usernameToFormField.parentNode
    );
  }
  // Add class to show username in red
  usernameToFormField.classList.add('username-not-found');
};

const removeUsernameInvalidWarning = () => {
  // If we added dynamic warning element, remove it
  if (document.getElementById(usernameWarningElementId) !== null) {
    document.getElementById(usernameWarningElementId).remove();
  }
  // Also if there was an error message from form validation in the server, remove it
  var matchingElement = returnUsernameWarningElement();
  if (matchingElement !== null) {
    matchingElement.remove();
  }

  // Remove username not found class
  usernameToFormField.classList.remove('username-not-found');
};

const checkUsername = async () => {
  const username = usernameToFormField.value.trim();
  if (!username) {
    removeUsernameInvalidWarning();
    return;
  }
  const query = new URLSearchParams({ username });
  try {
    const response = await fetch(`${usernameToFormField.dataset.checkUsernameUrl}?${query}`);
    if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) return;
    const { exists } = await response.json();
    if (usernameToFormField.value.trim() !== username || document.activeElement === usernameToFormField) return;
    if (exists) {
      removeUsernameInvalidWarning();
    } else {
      notifyUsernameInvalidWarning();
    }
  } catch {
    // The server validates the recipient when the form is submitted.
  }
};

if (usernameToFormField !== null) {
  usernameToFormField.addEventListener('input', removeUsernameInvalidWarning);
  usernameToFormField.addEventListener('blur', checkUsername);
}

// Username autocomplete functionality

import { addTypeAheadFeatures } from '../components/typeahead';

const fetchSuggestions = async inputElement => {
  const query = new URLSearchParams({ q: inputElement.value });
  const response = await fetch(
    inputElement.dataset.typeaheadSuggestionsUrl + '?' + query
  );
  const returnedData = await response.json();
  const suggestions = [];
  returnedData.forEach(username => {
    suggestions.push({
      label: '<div class="padding-1">' + username + '</div>',
      value: username,
    });
  });
  return suggestions;
};

const onSuggestionSelectedFromDropdown = (
  suggestion,
  suggestionsWrapper,
  inputElement
) => {
  suggestionsWrapper.classList.add('hidden');
  inputElement.value = suggestion.value;
  removeUsernameInvalidWarning();
};

if (usernameToFormField !== null) {
  wrapInDiv(usernameToFormField, 'typeahead-wrapper');
  addTypeAheadFeatures(
    usernameToFormField,
    fetchSuggestions,
    onSuggestionSelectedFromDropdown,
    usernameToFormField.parentNode
  );
}

const subjectCount = document.getElementById('subject-count');
if (subjectCount) {
  const subject = document.getElementById('id_subject');
  const updateCount = () => {
    subjectCount.textContent = `${subject.value.length}/${subject.maxLength}`;
    subjectCount.hidden = false;
  };
  subject.addEventListener('input', updateCount);
  updateCount();
  document.querySelector('.message-compose [aria-invalid="true"]')?.focus();
}
