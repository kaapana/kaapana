export const projectNameRules: Array<(value: string) => boolean | string> = [
  (v) => !!v || 'Required.',
  // 30 instead of 13: RACOON does not use the project name as a DICOM AE title.
  (v) => v.length <= 30 || 'Max 30 characters',
  (v) => v === v.toLowerCase() || 'Only lowercase characters are supported',
  (v) => !v.includes(' ') || 'Spaces are not allowed',
  (v) => v !== 'admin' || 'Name "admin" is reserved',
]
