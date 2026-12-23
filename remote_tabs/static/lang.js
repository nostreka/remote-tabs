// SPDX-License-Identifier: MPL-2.0
// The embedding app names its language in the fragment (#lang=en or #lang=pl).
// Without one, follow the browser language.
const app = new URLSearchParams(location.hash.slice(1)).get('lang')
export const pl = app ? /^pl\b/i.test(app) : /^pl\b|-PL$/i.test(navigator.language)
document.documentElement.lang = pl ? 'pl' : 'en'
export const t = (en, polish) => (pl ? polish : en)
