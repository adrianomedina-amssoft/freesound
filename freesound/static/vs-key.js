window.vsKey = (value, tr) => {
    const key = /^([A-G])([#b]?):(maj|min)$/.exec(value);
    const naturalNotes = { C: 0, D: 2, E: 4, F: 5, G: 7, A: 9, B: 11 };
    const noteLabels = { C: tr("C"), D: tr("D"), E: tr("E"), F: tr("F"), G: tr("G"), A: tr("A"), B: tr("B") };
    const sharps = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'];
    const flats = ['C', 'Db', 'D', 'Eb', 'E', 'F', 'Gb', 'G', 'Ab', 'A', 'Bb', 'B'];
    const keyNote = (shift) => {
      const [, letter, accidental] = key;
      const index = (naturalNotes[letter] + (accidental === '#' ? 1 : accidental === 'b' ? -1 : 0) + shift + 12) % 12;
      return shift === 0 ? letter + accidental : (shift < 0 ? flats : sharps)[index];
    };
    const keyName = (shift) => {
      if (!key) return tr("Key to confirm");
      const note = keyNote(shift);
      const localizedNote = noteLabels[note[0]] + ({ '#': '♯', b: '♭' }[note[1]] || '');
      const pattern = key[3] === 'maj' ? tr("%(note)s major") : tr("%(note)s minor");
      return pattern.replace('%(note)s', localizedNote);
    };
    return {key, keyName, keyNote};
};
