import { useEffect, useState } from "react";

// A text field whose value is a list (one item per line, or separated by commas).
//
// The forms used to turn the text into a list on every keystroke and write the list
// back into the field. That removes the newline you just typed (an empty line is not an
// item) and the space you just typed (items are trimmed), so you could not start a
// second line or type a space at the end of a word. This keeps the text exactly as
// typed and only reports the parsed list upward.
export function ParsedField<T>({ value, onChange, format, parse, multiline = true, rows, placeholder, className, disabled }: {
  value: T[];
  onChange: (items: T[]) => void;
  format: (items: T[]) => string;
  parse: (text: string) => T[];
  multiline?: boolean;
  rows?: number;
  placeholder?: string;
  className?: string;
  disabled?: boolean;
}) {
  const [text, setText] = useState(() => format(value));
  // When the list changes from outside (a row was removed, a draft was loaded), show
  // that. Typing never triggers this, because what was typed already parses to `value`.
  const outside = JSON.stringify(value);
  useEffect(() => {
    if (JSON.stringify(parse(text)) !== outside) setText(format(value));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [outside]);

  const change = (next: string) => { setText(next); onChange(parse(next)); };
  return multiline
    ? <textarea className={className} rows={rows} placeholder={placeholder} disabled={disabled} value={text} onChange={(e) => change(e.target.value)} />
    : <input className={className} placeholder={placeholder} disabled={disabled} value={text} onChange={(e) => change(e.target.value)} />;
}

export const parseLines = (s: string) => s.split("\n").map((x) => x.trim()).filter(Boolean);
export const formatLines = (items: string[]) => items.join("\n");
export const parseCommas = (s: string) => s.split(",").map((x) => x.trim()).filter(Boolean);
export const formatCommas = (items: string[]) => items.join(", ");
