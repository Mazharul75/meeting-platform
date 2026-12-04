// Bangla script -> "Banglish" (Bangla written in Latin letters, the way people type it in chat):
// "আমরা কাল মিটিং করবো" -> "amra kal miting korbo". Rule-based and instant, for readers who do
// not read Bangla script. It is a reading aid, not a translation: words stay Bangla.

const VOWELS = { "অ": "o", "আ": "a", "ই": "i", "ঈ": "i", "উ": "u", "ঊ": "u", "ঋ": "ri", "এ": "e", "ঐ": "oi", "ও": "o", "ঔ": "ou" };
const SIGNS = { "া": "a", "ি": "i", "ী": "i", "ু": "u", "ূ": "u", "ৃ": "ri", "ে": "e", "ৈ": "oi", "ো": "o", "ৌ": "ou" };
const CONSONANTS = {
  "ক": "k", "খ": "kh", "গ": "g", "ঘ": "gh", "ঙ": "ng", "চ": "ch", "ছ": "chh", "জ": "j", "ঝ": "jh", "ঞ": "n",
  "ট": "t", "ঠ": "th", "ড": "d", "ঢ": "dh", "ণ": "n", "ত": "t", "থ": "th", "দ": "d", "ধ": "dh", "ন": "n",
  "প": "p", "ফ": "f", "ব": "b", "ভ": "bh", "ম": "m", "য": "j", "র": "r", "ল": "l", "শ": "sh", "ষ": "sh",
  "স": "s", "হ": "h", "ড়": "r", "ঢ়": "rh", "য়": "y", "ৎ": "t",
};
const NUKTA_FORMS = { "ড": "ড়", "ঢ": "ঢ়", "য": "য়" }; // ড + ় (decomposed) is the same letter as ড়
const MODIFIERS = { "ং": "ng", "ঃ": "", "ঁ": "n" };
const VIRAMA = "্";
const NUKTA = "়";
const DIGITS = "০১২৩৪৫৬৭৮৯";
const BANGLA_RUN = /[ঀ-৿]+/g;

/** Splits one Bangla word into units: consonants (with their vowel sign or virama), vowels, signs. */
function units(word) {
  const chars = [...word];
  const out = [];
  for (let i = 0; i < chars.length; i++) {
    let ch = chars[i];
    if (chars[i + 1] === NUKTA && NUKTA_FORMS[ch]) {
      ch = NUKTA_FORMS[ch];
      i += 1;
    }
    if (CONSONANTS[ch] !== undefined) {
      const unit = { kind: "c", ch, sign: null, virama: false };
      if (SIGNS[chars[i + 1]] !== undefined) {
        unit.sign = chars[i + 1];
        i += 1;
      } else if (chars[i + 1] === VIRAMA) {
        unit.virama = true;
        i += 1;
      }
      out.push(unit);
    } else if (VOWELS[ch] !== undefined) {
      out.push({ kind: "v", ch });
    } else if (MODIFIERS[ch] !== undefined) {
      out.push({ kind: "m", ch });
    } else if (DIGITS.includes(ch)) {
      out.push({ kind: "d", ch: String(DIGITS.indexOf(ch)) });
    } else if (ch === "।") {
      out.push({ kind: "d", ch: "." });
    } else if (SIGNS[ch] !== undefined) {
      out.push({ kind: "v", ch: null, text: SIGNS[ch] }); // a stray sign: keep its sound
    }
  }
  return out;
}

const hasVowel = (u) => u && (u.kind === "v" || (u.kind === "c" && !u.virama));

/** Does this consonant say its built-in "o"? Bangla drops it at the end of a word and in the
 * middle of a word between two sounded syllables (VC.CV: "কর্‌ছি" -> "korchhi", "আমরা" -> "amra"). */
function inherentVowel(list, i) {
  const unit = list[i];
  if (unit.sign || unit.virama) return false;
  const next = list[i + 1];
  const prev = list[i - 1];
  if (!next) {
    // Last letter: silent, except after a cluster ("ধর্ম" -> "dhormo") or alone ("ক" -> "ko").
    if (!prev) return true;
    return prev.kind === "c" && prev.virama;
  }
  if (next.kind === "m") return true; // "রং" -> "rong"
  if (next.kind !== "c") return true;
  if (prev && hasVowel(prev) && !(prev.kind === "c" && prev.virama) && next.sign && !next.virama) {
    return unit.ch === "য" && Boolean(prev.virama); // dropped, except after ya-phala
  }
  return true;
}

export function wordToLatin(word) {
  const list = units(word.normalize("NFC"));
  let out = "";
  list.forEach((u, i) => {
    if (u.kind === "c") {
      const yaPhala = u.ch === "য" && list[i - 1]?.kind === "c" && list[i - 1].virama;
      out += yaPhala ? "y" : CONSONANTS[u.ch];
      if (u.sign) out += SIGNS[u.sign];
      else if (inherentVowel(list, i)) out += "o";
    } else if (u.kind === "v") {
      out += u.ch ? VOWELS[u.ch] : u.text;
    } else if (u.kind === "m") {
      out += MODIFIERS[u.ch];
    } else {
      out += u.ch;
    }
  });
  return out;
}

/** Every run of Bangla letters becomes Latin; English words, numbers and punctuation stay. */
export function toBanglish(text) {
  return (text || "").replace(BANGLA_RUN, (run) => wordToLatin(run)).replace(/।/g, ".");
}

export function hasBangla(text) {
  return /[ঀ-৿]/.test(text || "");
}
