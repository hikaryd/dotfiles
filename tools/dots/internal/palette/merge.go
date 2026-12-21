package palette

import (
	"regexp"
	"strings"
)

func replaceStarshipPalette(text, content string) string {
	start := regexp.MustCompile(`(?m)^#\s*Палитра[^\n]*\n\[palettes\.[^\n]+\]`).FindStringIndex(text)
	if start == nil {
		return text
	}
	end := len(text)
	for _, section := range regexp.MustCompile(`(?m)^\[[^\n]+\]`).FindAllStringIndex(text[start[1]:], -1) {
		offset := start[1] + section[0]
		if !strings.HasPrefix(text[offset:], "[palettes.") {
			end = offset
			// Разделитель перед следующей таблицей сохраняем побайтно.
			for end > start[1] && text[end-1] == '\n' {
				end--
			}
			if end < offset {
				end++
			}
			break
		}
	}
	return text[:start[0]] + content + text[end:]
}
