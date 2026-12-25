// editgo: BOM-proof atomic editor + read/write/exec wrapper (Go contender).
package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode"
	"unicode/utf16"
	"unicode/utf8"
	"unsafe"
)

var bomBytes = []byte{0xEF, 0xBB, 0xBF}

// xerr mimics a Python exception: Class is the exception type name and Msg
// is str(exception). Serve prefixes "Class: Msg"; CLI fails print Msg only.
type xerr struct {
	Class    string
	Msg      string
	JSONMsg  string
	JSONLine int
	JSONCol  int
	JSONPos  int
}

func (e *xerr) Error() string { return e.Class + ": " + e.Msg }

func opErr(msg string) *xerr   { return &xerr{Class: "OpError", Msg: msg} }
func valErr(msg string) *xerr  { return &xerr{Class: "ValueError", Msg: msg} }
func typeErr(msg string) *xerr { return &xerr{Class: "TypeError", Msg: msg} }
func keyErr(field string) *xerr {
	return &xerr{Class: "KeyError", Msg: pyReprStr(field)}
}
func fileNotFoundErr(path string) *xerr {
	return &xerr{Class: "FileNotFoundError",
		Msg: fmt.Sprintf("[Errno 2] No such file or directory: %s", pyReprStr(path))}
}

// osify classifies a Go os error into a Python-style OSError subclass error.
func osify(path string, err error) *xerr {
	if errors.Is(err, fs.ErrNotExist) {
		return fileNotFoundErr(path)
	}
	if errors.Is(err, fs.ErrPermission) {
		return &xerr{Class: "PermissionError",
			Msg: fmt.Sprintf("[Errno 13] Permission denied: %s", pyReprStr(path))}
	}
	if st, serr := os.Stat(path); serr == nil && st.IsDir() {
		return &xerr{Class: "IsADirectoryError",
			Msg: fmt.Sprintf("[Errno 21] Is a directory: %s", pyReprStr(path))}
	}
	return &xerr{Class: "OSError", Msg: err.Error()}
}

func pyBool(b bool) string {
	if b {
		return "True"
	}
	return "False"
}

func pyTypeName(v interface{}) string {
	switch t := v.(type) {
	case nil:
		return "NoneType"
	case bool:
		return "bool"
	case string:
		return "str"
	case JNum:
		if isFloatFormNum(string(t)) {
			return "float"
		}
		return "int"
	case JArr:
		return "list"
	case *JObj:
		return "dict"
	}
	return "object"
}

func isFloatFormNum(s string) bool {
	if s == "NaN" || s == "Infinity" || s == "-Infinity" {
		return true
	}
	return strings.ContainsAny(s, ".eE")
}

// pyReprStr renders a Python repr() of a string.
func pyReprStr(s string) string {
	quote := byte('\'')
	if strings.Contains(s, "'") && !strings.Contains(s, "\"") {
		quote = '"'
	}
	var sb strings.Builder
	sb.WriteByte(quote)
	for _, r := range s {
		switch {
		case r == '\\':
			sb.WriteString(`\\`)
		case byte(r) == quote && r < 0x80:
			sb.WriteByte('\\')
			sb.WriteRune(r)
		case r == '\n':
			sb.WriteString(`\n`)
		case r == '\r':
			sb.WriteString(`\r`)
		case r == '\t':
			sb.WriteString(`\t`)
		case r < 0x20 || r == 0x7f:
			fmt.Fprintf(&sb, `\x%02x`, r)
		case !unicode.IsPrint(r):
			if r < 0x100 {
				fmt.Fprintf(&sb, `\x%02x`, r)
			} else if r < 0x10000 {
				fmt.Fprintf(&sb, `\u%04x`, r)
			} else {
				fmt.Fprintf(&sb, `\U%08x`, r)
			}
		default:
			sb.WriteRune(r)
		}
	}
	sb.WriteByte(quote)
	return sb.String()
}

// pyReprVal renders Python repr() of a JSON-decoded value.
func pyReprVal(v interface{}) string {
	switch t := v.(type) {
	case nil:
		return "None"
	case bool:
		return pyBool(t)
	case string:
		return pyReprStr(t)
	case JNum:
		return string(t)
	case JArr:
		parts := make([]string, len(t))
		for i, el := range t {
			parts[i] = pyReprVal(el)
		}
		return "[" + strings.Join(parts, ", ") + "]"
	case *JObj:
		parts := make([]string, len(t.M))
		for i, m := range t.M {
			parts[i] = pyReprStr(m.K) + ": " + pyReprVal(m.V)
		}
		return "{" + strings.Join(parts, ", ") + "}"
	}
	return "None"
}

// pyStr renders Python str() of a JSON-decoded value.
func pyStr(v interface{}) string {
	switch t := v.(type) {
	case nil:
		return "None"
	case bool:
		return pyBool(t)
	case string:
		return t
	case JNum:
		return string(t)
	default:
		return pyReprVal(v)
	}
}

func pyTruthy(v interface{}) bool {
	switch t := v.(type) {
	case nil:
		return false
	case bool:
		return t
	case string:
		return len(t) > 0
	case JNum:
		s := string(t)
		if isFloatFormNum(s) {
			f, _ := numToFloat(s)
			return f != 0 || math.IsNaN(f)
		}
		return s != "0"
	case JArr:
		return len(t) > 0
	case *JObj:
		return len(t.M) > 0
	}
	return false
}

func numToFloat(s string) (float64, bool) {
	if s == "NaN" {
		return math.NaN(), true
	}
	if s == "Infinity" {
		return math.Inf(1), true
	}
	if s == "-Infinity" {
		return math.Inf(-1), true
	}
	f, err := strconv.ParseFloat(s, 64)
	if err != nil {
		var ne *strconv.NumError
		if errors.As(err, &ne) && errors.Is(ne.Err, strconv.ErrRange) {
			return f, true
		}
		return 0, false
	}
	return f, true
}

// pyParseInt validates like Python int(str) and returns the canonical decimal
// string (what str(int) would produce).
func pyParseInt(s string) (string, bool) {
	t := strings.TrimSpace(s)
	if t == "" {
		return "", false
	}
	i := 0
	neg := false
	if t[0] == '+' {
		i = 1
	} else if t[0] == '-' {
		neg = true
		i = 1
	}
	rest := t[i:]
	if rest == "" {
		return "", false
	}
	// digits with single underscores between digits
	for j := 0; j < len(rest); j++ {
		c := rest[j]
		if c >= '0' && c <= '9' {
			continue
		}
		if c == '_' && j > 0 && j+1 < len(rest) &&
			rest[j-1] >= '0' && rest[j-1] <= '9' &&
			rest[j+1] >= '0' && rest[j+1] <= '9' {
			continue
		}
		return "", false
	}
	d := strings.ReplaceAll(rest, "_", "")
	d = strings.TrimLeft(d, "0")
	if d == "" {
		return "0", true
	}
	if neg {
		return "-" + d, true
	}
	return d, true
}

func intLitMsg(s string) string {
	return fmt.Sprintf("invalid literal for int() with base 10: %s", pyReprStr(s))
}

func floatConvMsg(s string) string {
	return fmt.Sprintf("could not convert string to float: %s", pyReprStr(s))
}

// clampParseInt64 parses a canonical decimal string, clamping on overflow.
func clampParseInt64(s string) int64 {
	n, err := strconv.ParseInt(s, 10, 64)
	if err != nil {
		if strings.HasPrefix(s, "-") {
			return math.MinInt64
		}
		return math.MaxInt64
	}
	return n
}

var pyFloatDecimalRe *regexp.Regexp
var pyFloatDecimalReOnce sync.Once

// floatDecimalRe compiles the Python-float pattern lazily so --help and
// other non-float paths pay no regexp compile cost at startup.
func floatDecimalRe() *regexp.Regexp {
	pyFloatDecimalReOnce.Do(func() {
		pyFloatDecimalRe = regexp.MustCompile(`^[+-]?(?:\d(?:_?\d)*(\.(?:\d(?:_?\d)*)?)?|\.\d(?:_?\d)*)(?:[eE][+-]?\d(?:_?\d)*)?$`)
	})
	return pyFloatDecimalRe
}

// pyParseFloat validates like Python float(str).
func pyParseFloat(s string) (float64, bool) {
	t := strings.TrimSpace(s)
	if t == "" {
		return 0, false
	}
	rest := t
	neg := false
	if strings.HasPrefix(rest, "+") {
		rest = rest[1:]
	} else if strings.HasPrefix(rest, "-") {
		neg = true
		rest = rest[1:]
	}
	low := strings.ToLower(rest)
	if low == "inf" || low == "infinity" {
		if neg {
			return math.Inf(-1), true
		}
		return math.Inf(1), true
	}
	if low == "nan" {
		return math.NaN(), true
	}
	if !floatDecimalRe().MatchString(t) {
		return 0, false
	}
	clean := strings.ReplaceAll(t, "_", "")
	f, err := strconv.ParseFloat(clean, 64)
	if err != nil {
		var ne *strconv.NumError
		if errors.As(err, &ne) && errors.Is(ne.Err, strconv.ErrRange) {
			return f, true
		}
		return 0, false
	}
	return f, true
}

func pyIsInt(s string) bool {
	_, ok := pyParseInt(s)
	return ok
}

func pyIsFloat(s string) bool {
	_, ok := pyParseFloat(s)
	return ok
}

// pyReprFloat renders a float64 the way Python repr(float) does (which is
// what json.dumps emits for floats).
func pyReprFloat(f float64) string {
	if math.IsNaN(f) {
		return "NaN"
	}
	if math.IsInf(f, 1) {
		return "Infinity"
	}
	if math.IsInf(f, -1) {
		return "-Infinity"
	}
	if f == 0 {
		if math.Signbit(f) {
			return "-0.0"
		}
		return "0.0"
	}
	s := strconv.FormatFloat(f, 'e', -1, 64) // e.g. "-1.2345e+06"
	neg := false
	if strings.HasPrefix(s, "-") {
		neg = true
		s = s[1:]
	}
	ep := strings.IndexByte(s, 'e')
	mant := s[:ep]
	exp, _ := strconv.Atoi(s[ep+1:])
	digits := strings.Replace(mant, ".", "", 1)
	decpt := exp + 1
	var out string
	if decpt <= -4 || decpt > 16 {
		m := digits[:1]
		if len(digits) > 1 {
			m += "." + digits[1:]
		}
		es := "+"
		ea := exp
		if exp < 0 {
			es = "-"
			ea = -exp
		}
		ed := strconv.Itoa(ea)
		if ea < 10 {
			ed = "0" + ed
		}
		out = m + "e" + es + ed
	} else if decpt <= 0 {
		out = "0." + strings.Repeat("0", -decpt) + digits
	} else if decpt >= len(digits) {
		out = digits + strings.Repeat("0", decpt-len(digits)) + ".0"
	} else {
		out = digits[:decpt] + "." + digits[decpt:]
	}
	if neg {
		return "-" + out
	}
	return out
}

func clampFloatToInt64(f float64) int64 {
	if f >= 9.223372036854776e18 {
		return math.MaxInt64
	}
	if f <= -9.223372036854776e18 {
		return math.MinInt64
	}
	return int64(f)
}

// pyIntValue converts a JSON value like Python int(v).
func pyIntValue(v interface{}) (int64, *xerr) {
	switch t := v.(type) {
	case JNum:
		s := string(t)
		if isFloatFormNum(s) {
			f, _ := numToFloat(s)
			if math.IsNaN(f) {
				return 0, valErr("cannot convert float NaN to integer")
			}
			if math.IsInf(f, 0) {
				return 0, &xerr{Class: "OverflowError", Msg: "cannot convert float infinity to integer"}
			}
			return clampFloatToInt64(f), nil
		}
		return clampParseInt64(s), nil
	case string:
		cs, ok := pyParseInt(t)
		if !ok {
			return 0, valErr(intLitMsg(t))
		}
		return clampParseInt64(cs), nil
	case bool:
		if t {
			return 1, nil
		}
		return 0, nil
	case nil:
		return 0, typeErr("int() argument must be a string, a bytes-like object or a real number, not 'NoneType'")
	default:
		return 0, typeErr(fmt.Sprintf("int() argument must be a string, a bytes-like object or a real number, not '%s'", pyTypeName(v)))
	}
}

// pyFloatValue converts a JSON value like Python float(v).
func pyFloatValue(v interface{}) (float64, *xerr) {
	switch t := v.(type) {
	case JNum:
		f, _ := numToFloat(string(t))
		return f, nil
	case string:
		f, ok := pyParseFloat(t)
		if !ok {
			return 0, valErr(floatConvMsg(t))
		}
		return f, nil
	case bool:
		if t {
			return 1, nil
		}
		return 0, nil
	case nil:
		return 0, typeErr("float() argument must be a string or a real number, not 'NoneType'")
	default:
		return 0, typeErr(fmt.Sprintf("float() argument must be a string or a real number, not '%s'", pyTypeName(v)))
	}
}

// parseCountStr mirrors parse_count for a string spec: "any", ">=N", or "N".
func parseCountStr(spec string) (string, int64, *xerr) {
	if spec == "any" {
		return "any", 0, nil
	}
	if strings.HasPrefix(spec, ">=") {
		cs, ok := pyParseInt(spec[2:])
		if !ok {
			return "", 0, valErr(intLitMsg(spec[2:]))
		}
		return "min", clampParseInt64(cs), nil
	}
	cs, ok := pyParseInt(spec)
	if !ok {
		return "", 0, valErr(intLitMsg(spec))
	}
	return "eq", clampParseInt64(cs), nil
}

// parseCountVal mirrors parse_count for a JSON value (string or number).
func parseCountVal(spec interface{}) (string, int64, *xerr) {
	if s, ok := spec.(string); ok {
		return parseCountStr(s)
	}
	n, err := pyIntValue(spec)
	if err != nil {
		return "", 0, err
	}
	return "eq", n, nil
}

func specRepr(kind string, n int64) string {
	return fmt.Sprintf("('%s', %d)", kind, n)
}

func countOk(found int, kind string, n int64) bool {
	switch kind {
	case "any":
		return true
	case "min":
		return int64(found) >= n
	default:
		return int64(found) == n
	}
}

// ---- Ordered JSON value model (dict order preserved like Python) ----

type JNum string

type JMember struct {
	K string
	V interface{}
}

type JObj struct {
	M []JMember
}

func (o *JObj) Get(k string) (interface{}, bool) {
	for _, m := range o.M {
		if m.K == k {
			return m.V, true
		}
	}
	return nil, false
}

func (o *JObj) Set(k string, v interface{}) {
	for i := range o.M {
		if o.M[i].K == k {
			o.M[i].V = v
			return
		}
	}
	o.M = append(o.M, JMember{K: k, V: v})
}

type JArr []interface{}

// ---- Hand-rolled JSON parser with Python-style errors ----

type jParser struct {
	s   string
	pos int
}

func (p *jParser) fail(msg string, pos int) *xerr {
	line := 1
	lastNL := -1
	for i := 0; i < pos && i < len(p.s); i++ {
		if p.s[i] == '\n' {
			line++
			lastNL = i
		}
	}
	col := pos - lastNL
	return &xerr{
		Class:    "JSONDecodeError",
		Msg:      fmt.Sprintf("%s: line %d column %d (char %d)", msg, line, col, pos),
		JSONMsg:  msg,
		JSONLine: line,
		JSONCol:  col,
		JSONPos:  pos,
	}
}

func (p *jParser) skipWS() {
	for p.pos < len(p.s) {
		switch p.s[p.pos] {
		case ' ', '\t', '\n', '\r':
			p.pos++
		default:
			return
		}
	}
}

func isDigit(c byte) bool { return c >= '0' && c <= '9' }

func (p *jParser) parseValue() (interface{}, *xerr) {
	p.skipWS()
	if p.pos >= len(p.s) {
		return nil, p.fail("Expecting value", p.pos)
	}
	switch c := p.s[p.pos]; {
	case c == '{':
		return p.parseObject()
	case c == '[':
		return p.parseArray()
	case c == '"':
		return p.parseString()
	case c == 't':
		if strings.HasPrefix(p.s[p.pos:], "true") {
			p.pos += 4
			return true, nil
		}
		return nil, p.fail("Expecting value", p.pos)
	case c == 'f':
		if strings.HasPrefix(p.s[p.pos:], "false") {
			p.pos += 5
			return false, nil
		}
		return nil, p.fail("Expecting value", p.pos)
	case c == 'n':
		if strings.HasPrefix(p.s[p.pos:], "null") {
			p.pos += 4
			return nil, nil
		}
		return nil, p.fail("Expecting value", p.pos)
	case c == 'N':
		if strings.HasPrefix(p.s[p.pos:], "NaN") {
			p.pos += 3
			return JNum("NaN"), nil
		}
		return nil, p.fail("Expecting value", p.pos)
	case c == 'I':
		if strings.HasPrefix(p.s[p.pos:], "Infinity") {
			p.pos += 8
			return JNum("Infinity"), nil
		}
		return nil, p.fail("Expecting value", p.pos)
	case c == '-' || isDigit(c):
		return p.parseNumber()
	default:
		return nil, p.fail("Expecting value", p.pos)
	}
}

func (p *jParser) parseObject() (interface{}, *xerr) {
	p.pos++ // '{'
	obj := &JObj{}
	p.skipWS()
	if p.pos < len(p.s) && p.s[p.pos] == '}' {
		p.pos++
		return obj, nil
	}
	for {
		p.skipWS()
		if p.pos >= len(p.s) || p.s[p.pos] != '"' {
			return nil, p.fail("Expecting property name enclosed in double quotes", p.pos)
		}
		kv, err := p.parseString()
		if err != nil {
			return nil, err
		}
		key := kv.(string)
		p.skipWS()
		if p.pos >= len(p.s) || p.s[p.pos] != ':' {
			return nil, p.fail("Expecting ':' delimiter", p.pos)
		}
		p.pos++
		val, err := p.parseValue()
		if err != nil {
			return nil, err
		}
		obj.Set(key, val)
		p.skipWS()
		if p.pos < len(p.s) && p.s[p.pos] == ',' {
			p.pos++
			continue
		}
		if p.pos < len(p.s) && p.s[p.pos] == '}' {
			p.pos++
			return obj, nil
		}
		return nil, p.fail("Expecting ',' delimiter", p.pos)
	}
}

func (p *jParser) parseArray() (interface{}, *xerr) {
	p.pos++ // '['
	arr := JArr{}
	p.skipWS()
	if p.pos < len(p.s) && p.s[p.pos] == ']' {
		p.pos++
		return arr, nil
	}
	for {
		val, err := p.parseValue()
		if err != nil {
			return nil, err
		}
		arr = append(arr, val)
		p.skipWS()
		if p.pos < len(p.s) && p.s[p.pos] == ',' {
			p.pos++
			continue
		}
		if p.pos < len(p.s) && p.s[p.pos] == ']' {
			p.pos++
			return arr, nil
		}
		return nil, p.fail("Expecting ',' delimiter", p.pos)
	}
}

func (p *jParser) readHex4() (int, bool) {
	if p.pos+4 > len(p.s) {
		return 0, false
	}
	v := 0
	for i := 0; i < 4; i++ {
		c := p.s[p.pos+i]
		var d int
		switch {
		case c >= '0' && c <= '9':
			d = int(c - '0')
		case c >= 'a' && c <= 'f':
			d = int(c-'a') + 10
		case c >= 'A' && c <= 'F':
			d = int(c-'A') + 10
		default:
			return 0, false
		}
		v = v*16 + d
	}
	p.pos += 4
	return v, true
}

func (p *jParser) parseString() (interface{}, *xerr) {
	start := p.pos
	p.pos++ // opening quote
	var sb strings.Builder
	for {
		if p.pos >= len(p.s) {
			return nil, p.fail("Unterminated string starting at", start)
		}
		c := p.s[p.pos]
		if c == '"' {
			p.pos++
			return sb.String(), nil
		}
		if c == '\\' {
			escPos := p.pos
			p.pos++
			if p.pos >= len(p.s) {
				return nil, p.fail("Unterminated string starting at", start)
			}
			e := p.s[p.pos]
			p.pos++
			switch e {
			case '"', '\\', '/':
				sb.WriteByte(e)
			case 'b':
				sb.WriteByte(0x08)
			case 'f':
				sb.WriteByte(0x0c)
			case 'n':
				sb.WriteByte('\n')
			case 'r':
				sb.WriteByte('\r')
			case 't':
				sb.WriteByte('\t')
			case 'u':
				cp, ok := p.readHex4()
				if !ok {
					return nil, p.fail(`Invalid \uXXXX escape`, escPos)
				}
				if cp >= 0xD800 && cp <= 0xDBFF {
					combined := false
					if p.pos+1 < len(p.s) && p.s[p.pos] == '\\' && p.s[p.pos+1] == 'u' {
						save := p.pos
						p.pos += 2
						if lo, ok2 := p.readHex4(); ok2 && lo >= 0xDC00 && lo <= 0xDFFF {
							cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00)
							combined = true
						} else {
							p.pos = save
						}
					}
					if combined {
						sb.WriteRune(rune(cp))
					} else {
						sb.WriteRune(0xFFFD)
					}
				} else if cp >= 0xDC00 && cp <= 0xDFFF {
					sb.WriteRune(0xFFFD)
				} else {
					sb.WriteRune(rune(cp))
				}
			default:
				return nil, p.fail(`Invalid \escape`, escPos)
			}
			continue
		}
		if c < 0x20 {
			return nil, p.fail("Invalid control character at", p.pos)
		}
		sb.WriteByte(c)
		p.pos++
	}
}

func (p *jParser) parseNumber() (interface{}, *xerr) {
	start := p.pos
	if strings.HasPrefix(p.s[p.pos:], "-Infinity") {
		p.pos += 9
		return JNum("-Infinity"), nil
	}
	i := p.pos
	if i < len(p.s) && p.s[i] == '-' {
		i++
	}
	intDigits := 0
	if i < len(p.s) && p.s[i] == '0' {
		i++
		intDigits = 1
	} else if i < len(p.s) && p.s[i] >= '1' && p.s[i] <= '9' {
		for i < len(p.s) && isDigit(p.s[i]) {
			i++
			intDigits++
		}
	}
	if intDigits == 0 {
		return nil, p.fail("Expecting value", start)
	}
	isFloat := false
	if i < len(p.s) && p.s[i] == '.' && i+1 < len(p.s) && isDigit(p.s[i+1]) {
		isFloat = true
		i++
		for i < len(p.s) && isDigit(p.s[i]) {
			i++
		}
	}
	if i < len(p.s) && (p.s[i] == 'e' || p.s[i] == 'E') {
		j := i + 1
		if j < len(p.s) && (p.s[j] == '+' || p.s[j] == '-') {
			j++
		}
		if j < len(p.s) && isDigit(p.s[j]) {
			isFloat = true
			i = j
			for i < len(p.s) && isDigit(p.s[i]) {
				i++
			}
		}
	}
	tok := p.s[start:i]
	p.pos = i
	if !isFloat {
		if tok == "-0" {
			tok = "0"
		}
		return JNum(tok), nil
	}
	f, _ := strconv.ParseFloat(tok, 64)
	return JNum(pyReprFloat(f)), nil
}

// parseJSONDoc parses a whole JSON document like Python json.loads.
func parseJSONDoc(text string) (interface{}, *xerr) {
	p := &jParser{s: text}
	v, err := p.parseValue()
	if err != nil {
		return nil, err
	}
	p.skipWS()
	if p.pos < len(p.s) {
		return nil, p.fail("Extra data", p.pos)
	}
	return v, nil
}

// ---- JSON encoder (Python dumps style) ----

// pyEncStr quotes a string like json.dumps(..., ensure_ascii=False).
func pyEncStr(s string) string {
	var sb strings.Builder
	sb.WriteByte('"')
	for i := 0; i < len(s); i++ {
		c := s[i]
		switch c {
		case '"':
			sb.WriteString(`\"`)
		case '\\':
			sb.WriteString(`\\`)
		case '\n':
			sb.WriteString(`\n`)
		case '\r':
			sb.WriteString(`\r`)
		case '\t':
			sb.WriteString(`\t`)
		case 0x08:
			sb.WriteString(`\b`)
		case 0x0c:
			sb.WriteString(`\f`)
		default:
			if c < 0x20 {
				fmt.Fprintf(&sb, `\u%04x`, c)
			} else {
				sb.WriteByte(c)
			}
		}
	}
	sb.WriteByte('"')
	return sb.String()
}

func encJSON(v interface{}, indent string, pretty bool) string {
	switch t := v.(type) {
	case nil:
		return "null"
	case bool:
		if t {
			return "true"
		}
		return "false"
	case string:
		return pyEncStr(t)
	case JNum:
		return string(t)
	case *JObj:
		if len(t.M) == 0 {
			return "{}"
		}
		inner := indent + "  "
		parts := make([]string, len(t.M))
		for i, m := range t.M {
			prefix := ""
			if pretty {
				prefix = inner
			}
			parts[i] = prefix + pyEncStr(m.K) + ": " + encJSON(m.V, inner, pretty)
		}
		if pretty {
			return "{\n" + strings.Join(parts, ",\n") + "\n" + indent + "}"
		}
		return "{" + strings.Join(parts, ", ") + "}"
	case JArr:
		if len(t) == 0 {
			return "[]"
		}
		inner := indent + "  "
		parts := make([]string, len(t))
		for i, el := range t {
			prefix := ""
			if pretty {
				prefix = inner
			}
			parts[i] = prefix + encJSON(el, inner, pretty)
		}
		if pretty {
			return "[\n" + strings.Join(parts, ",\n") + "\n" + indent + "]"
		}
		return "[" + strings.Join(parts, ", ") + "]"
	}
	return "null"
}

func dumpsIndent2(v interface{}) string { return encJSON(v, "", true) }
func encCompact(v interface{}) string   { return encJSON(v, "", false) }

// ---- Newline helpers (mirror incumbent dominant_nl / to_file_nl) ----

func dominantNL(text string) string {
	if strings.Contains(text, "\r\n") {
		return "\r\n"
	}
	return "\n"
}

func toNL(frag, nl string) string {
	// Effective target: CRLF only when nl is CRLF, else LF (matches the
	// previous three-pass ReplaceAll chain for every nl value).
	target := "\n"
	if nl == "\r\n" {
		target = "\r\n"
	}
	if target == "\n" && strings.IndexByte(frag, '\r') < 0 {
		return frag
	}
	if target == "\r\n" && strings.IndexByte(frag, '\n') < 0 && strings.IndexByte(frag, '\r') < 0 {
		return frag
	}
	var b strings.Builder
	b.Grow(len(frag) + 16)
	for i := 0; i < len(frag); i++ {
		switch frag[i] {
		case '\r':
			if i+1 < len(frag) && frag[i+1] == '\n' {
				i++
			}
			b.WriteString(target)
		case '\n':
			b.WriteString(target)
		default:
			b.WriteByte(frag[i])
		}
	}
	return b.String()
}

// ---- Python splitlines ----

func splitlinesPy(text string) []string {
	var out []string
	start := 0
	i := 0
	n := len(text)
	for i < n {
		c := text[i]
		if c < 0x80 {
			if c == '\n' || c == '\v' || c == '\f' || c == 0x1c || c == 0x1d || c == 0x1e {
				out = append(out, text[start:i])
				i++
				start = i
				continue
			}
			if c == '\r' {
				out = append(out, text[start:i])
				i++
				if i < n && text[i] == '\n' {
					i++
				}
				start = i
				continue
			}
			i++
			continue
		}
		r, size := utf8.DecodeRuneInString(text[i:])
		if r == 0x85 || r == 0x2028 || r == 0x2029 {
			out = append(out, text[start:i])
			i += size
			start = i
			continue
		}
		i += size
	}
	if start < n {
		out = append(out, text[start:])
	}
	return out
}

// linesKeepEnds splits after each '\n' (input should be LF-normalized).
func linesKeepEnds(text string) []string {
	if text == "" {
		return nil
	}
	out := make([]string, 0, strings.Count(text, "\n")+1)
	start := 0
	for {
		i := strings.IndexByte(text[start:], '\n')
		if i < 0 {
			break
		}
		end := start + i + 1
		out = append(out, text[start:end])
		start = end
	}
	if start < len(text) {
		out = append(out, text[start:])
	}
	return out
}

// ---- File helpers ----

func stripBOMStr(s string) string {
	return strings.TrimPrefix(s, string(bomBytes))
}

// ---- Uniform encoding extension v2 ----

type fileEnc int

const (
	encUTF8 fileEnc = iota
	encUTF16LE
	encUTF16BE
	encLatin1
)

var utf16LEBOM = []byte{0xFF, 0xFE}
var utf16BEBOM = []byte{0xFE, 0xFF}

func sniffEnc(raw []byte) fileEnc {
	switch {
	case bytes.HasPrefix(raw, utf16LEBOM):
		return encUTF16LE
	case bytes.HasPrefix(raw, utf16BEBOM):
		return encUTF16BE
	case bytes.HasPrefix(raw, bomBytes):
		return encUTF8
	case utf8.Valid(raw):
		return encUTF8
	}
	lim := 8192
	if len(raw) < lim {
		lim = len(raw)
	}
	if bytes.IndexByte(raw[:lim], 0) >= 0 {
		return encUTF8
	}
	return encLatin1
}

func decodeLatin1(raw []byte) string {
	runes := make([]rune, len(raw))
	for i, b := range raw {
		runes[i] = rune(b)
	}
	return string(runes)
}

func canEncodeLatin1(text string) bool {
	for _, r := range text {
		if r > 0xFF {
			return false
		}
	}
	return true
}

func encodeLatin1Strict(text string) ([]byte, bool) {
	out := make([]byte, 0, len(text))
	for _, r := range text {
		if r > 0xFF {
			return nil, false
		}
		out = append(out, byte(r))
	}
	return out, true
}

func hasAnyBOM(raw []byte) bool {
	return bytes.HasPrefix(raw, bomBytes) || bytes.HasPrefix(raw, utf16LEBOM) || bytes.HasPrefix(raw, utf16BEBOM)
}

func boolLower(b bool) string {
	if b {
		return "true"
	}
	return "false"
}

func decodeUTF16Strict(raw []byte, enc fileEnc) (string, bool) {
	body := raw[2:]
	if len(body)%2 != 0 {
		return "", false
	}
	units := make([]uint16, 0, len(body)/2)
	for i := 0; i+1 < len(body); i += 2 {
		if enc == encUTF16LE {
			units = append(units, uint16(body[i])|uint16(body[i+1])<<8)
		} else {
			units = append(units, uint16(body[i])<<8|uint16(body[i+1]))
		}
	}
	for i := 0; i < len(units); {
		u := units[i]
		if u >= 0xD800 && u <= 0xDBFF {
			if i+1 >= len(units) || units[i+1] < 0xDC00 || units[i+1] > 0xDFFF {
				return "", false
			}
			i += 2
			continue
		}
		if u >= 0xDC00 && u <= 0xDFFF {
			return "", false
		}
		i++
	}
	return string(utf16.Decode(units)), true
}

func tryDecodeRaw(raw []byte, enc fileEnc) (string, bool) {
	if enc == encUTF16LE || enc == encUTF16BE {
		if len(raw) < 2 {
			return "", false
		}
		return decodeUTF16Strict(raw, enc)
	}
	if enc == encLatin1 {
		return decodeLatin1(raw), true
	}
	body := bytes.TrimPrefix(raw, bomBytes)
	if !utf8.Valid(body) {
		return "", false
	}
	return string(body), true
}

func encodeText(text string, enc fileEnc) []byte {
	switch enc {
	case encUTF16LE:
		units := utf16.Encode([]rune(text))
		out := make([]byte, 0, 2+len(units)*2)
		out = append(out, utf16LEBOM...)
		for _, u := range units {
			out = append(out, byte(u), byte(u>>8))
		}
		return out
	case encUTF16BE:
		units := utf16.Encode([]rune(text))
		out := make([]byte, 0, 2+len(units)*2)
		out = append(out, utf16BEBOM...)
		for _, u := range units {
			out = append(out, byte(u>>8), byte(u))
		}
		return out
	case encLatin1:
		b, ok := encodeLatin1Strict(text)
		if !ok {
			return nil
		}
		return b
	default:
		return []byte(text)
	}
}

func tryEncodeText(text string, enc fileEnc) ([]byte, bool) {
	if enc == encLatin1 {
		return encodeLatin1Strict(text)
	}
	return encodeText(text, enc), true
}

func decodeStrict(path string, raw []byte) (string, fileEnc, *xerr) {
	enc := sniffEnc(raw)
	if enc == encUTF16LE || enc == encUTF16BE {
		text, ok := decodeUTF16Strict(raw, enc)
		if !ok {
			return "", enc, opErr(fmt.Sprintf("%s: cannot decode as utf-16 text", path))
		}
		if strings.ContainsRune(text, '\x00') {
			return "", enc, opErr(fmt.Sprintf("%s: binary file (refusing to decode as text)", path))
		}
		return text, enc, nil
	}
	if enc == encLatin1 {
		return decodeLatin1(raw), enc, nil
	}
	lim := 8192
	if len(raw) < lim {
		lim = len(raw)
	}
	if bytes.IndexByte(raw[:lim], 0) >= 0 {
		return "", enc, opErr(fmt.Sprintf("%s: binary file (refusing to decode as text)", path))
	}
	body := bytes.TrimPrefix(raw, bomBytes)
	if !utf8.Valid(body) {
		return "", enc, opErr(fmt.Sprintf("%s: cannot decode as utf-8 text", path))
	}
	return string(body), enc, nil
}

func readTextEnc(path string) (string, []byte, fileEnc, *xerr) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return "", nil, encUTF8, osify(path, err)
	}
	text, enc, derr := decodeStrict(path, raw)
	if derr != nil {
		return "", raw, enc, derr
	}
	return text, raw, enc, nil
}

func readText(path string) (string, []byte, *xerr) {
	text, raw, _, err := readTextEnc(path)
	return text, raw, err
}

func fragText(path string) (string, *xerr) {
	text, _, _, err := readTextEnc(path)
	return text, err
}

func sha256Hex(raw []byte) string {
	sum := sha256.Sum256(raw)
	return hex.EncodeToString(sum[:])
}

func writeAtomic(path, text string, backup, sync bool) *xerr {
	return writeAtomicEnc(path, text, backup, sync, encUTF8)
}

var kernel32DLL = syscall.NewLazyDLL("kernel32.dll")
var procGetFileInformationByHandle = kernel32DLL.NewProc("GetFileInformationByHandle")

type byHandleFileInformation struct {
	FileAttributes     uint32
	CreationTime       syscall.Filetime
	LastAccessTime     syscall.Filetime
	LastWriteTime      syscall.Filetime
	VolumeSerialNumber uint32
	FileSizeHigh       uint32
	FileSizeLow        uint32
	NumberOfLinks      uint32
	FileIndexHigh      uint32
	FileIndexLow       uint32
}

func fileLinkCount(path string) (uint32, bool) {
	f, err := os.OpenFile(path, os.O_RDONLY, 0)
	if err != nil {
		return 0, false
	}
	defer f.Close()
	var info byHandleFileInformation
	r1, _, _ := procGetFileInformationByHandle.Call(uintptr(f.Fd()), uintptr(unsafe.Pointer(&info)))
	if r1 == 0 {
		return 0, false
	}
	return info.NumberOfLinks, true
}

func writeAtomicEnc(path, text string, backup, sync bool, enc fileEnc, origRawOpt ...[]byte) *xerr {
	var origRaw []byte
	if len(origRawOpt) > 0 {
		origRaw = origRawOpt[0]
	}
	body := text
	if strings.HasPrefix(body, "\ufeff") {
		body = body[len("\ufeff"):]
	}
	data, encOK := tryEncodeText(body, enc)
	if !encOK {
		return opErr(fmt.Sprintf("%s: cannot encode as latin-1 text", path))
	}
	abs, err := filepath.Abs(path)
	if err != nil {
		return osify(path, err)
	}
	writePath := path
	if lst, lerr := os.Lstat(abs); lerr == nil && lst.Mode()&os.ModeSymlink != 0 {
		resolved, rerr := filepath.EvalSymlinks(abs)
		if rerr != nil {
			return opErr(fmt.Sprintf("%s: dangling symlink", path))
		}
		if !filepath.IsAbs(resolved) {
			resolved, _ = filepath.Abs(resolved)
		}
		writePath = resolved
	} else if lerr != nil && !errors.Is(lerr, fs.ErrNotExist) {
		return osify(path, lerr)
	}
	targetAbs := writePath
	if writePath == path {
		targetAbs = abs
	} else if !filepath.IsAbs(targetAbs) {
		targetAbs, _ = filepath.Abs(targetAbs)
	}
	dir := filepath.Dir(targetAbs)
	if _, serr := os.Stat(dir); serr != nil {
		if err := os.MkdirAll(dir, 0777); err != nil {
			return osify(path, err)
		}
	}
	if backup {
		if origRaw != nil {
			if werr := os.WriteFile(writePath+".pre-edit.bak", origRaw, 0666); werr != nil {
				return osify(writePath+".pre-edit.bak", werr)
			}
		} else if _, serr := os.Stat(writePath); serr == nil {
			orig, rerr := os.ReadFile(writePath)
			if rerr != nil {
				return osify(path, rerr)
			}
			if werr := os.WriteFile(writePath+".pre-edit.bak", orig, 0666); werr != nil {
				return osify(writePath+".pre-edit.bak", werr)
			}
		}
	}
	if nlink, ok := fileLinkCount(writePath); ok && nlink > 1 {
		fh, oerr := os.OpenFile(writePath, os.O_WRONLY|os.O_TRUNC, 0666)
		if oerr != nil {
			return osify(path, oerr)
		}
		if _, werr := fh.Write(data); werr != nil {
			fh.Close()
			return osify(path, werr)
		}
		if sync {
			if serr2 := fh.Sync(); serr2 != nil {
				fh.Close()
				return osify(path, serr2)
			}
		}
		if cerr := fh.Close(); cerr != nil {
			return osify(path, cerr)
		}
		return nil
	}
	tmp, err := os.CreateTemp(dir, ".edit-*.tmp")
	if err != nil {
		return osify(path, err)
	}
	tmpName := tmp.Name()
	committed := false
	defer func() {
		if !committed {
			tmp.Close()
			os.Remove(tmpName)
		}
	}()
	if _, err := tmp.Write(data); err != nil {
		return osify(path, err)
	}
	if sync {
		if err := tmp.Sync(); err != nil {
			return osify(path, err)
		}
	}
	if err := tmp.Close(); err != nil {
		return osify(path, err)
	}
	if err := os.Rename(tmpName, writePath); err != nil {
		return osify(path, err)
	}
	committed = true
	return nil
}

func isJSONPath(path string) bool {
	return strings.HasSuffix(strings.ToLower(path), ".json")
}

func checkJSON(path, text string) *xerr {
	if !isJSONPath(path) {
		return nil
	}
	if _, err := parseJSONDoc(text); err == nil {
		return nil
	} else {
		if _, err2 := parseJSONDoc(stripJSONC(text)); err2 == nil {
			return nil
		}
		return err
	}
}

func stripJSONC(s string) string {
	var b strings.Builder
	b.Grow(len(s))
	i := 0
	for i < len(s) {
		c := s[i]
		if c == '"' {
			b.WriteByte(c)
			i++
			for i < len(s) {
				b.WriteByte(s[i])
				if s[i] == '\\' && i+1 < len(s) {
					i++
					b.WriteByte(s[i])
					i++
					continue
				}
				if s[i] == '"' {
					i++
					break
				}
				i++
			}
			continue
		}
		if c == '/' && i+1 < len(s) && s[i+1] == '/' {
			b.WriteByte(' ')
			for i < len(s) && s[i] != '\n' {
				i++
			}
			continue
		}
		if c == '/' && i+1 < len(s) && s[i+1] == '*' {
			b.WriteByte(' ')
			i += 2
			for i < len(s) {
				if s[i] == '\n' {
					b.WriteByte('\n')
					i++
					continue
				}
				if s[i] == '*' && i+1 < len(s) && s[i+1] == '/' {
					i += 2
					break
				}
				i++
			}
			continue
		}
		if c == ',' {
			j := i + 1
			for j < len(s) {
				if s[j] == ' ' || s[j] == '\t' || s[j] == '\n' || s[j] == '\r' {
					j++
					continue
				}
				if s[j] == '/' && j+1 < len(s) && s[j+1] == '/' {
					for j < len(s) && s[j] != '\n' {
						j++
					}
					continue
				}
				if s[j] == '/' && j+1 < len(s) && s[j+1] == '*' {
					j += 2
					for j < len(s) && !(s[j] == '*' && j+1 < len(s) && s[j+1] == '/') {
						j++
					}
					if j < len(s) {
						j += 2
					}
					continue
				}
				break
			}
			if j < len(s) && (s[j] == '}' || s[j] == ']') {
				i++
				continue
			}
			b.WriteByte(c)
			i++
			continue
		}
		b.WriteByte(c)
		i++
	}
	return b.String()
}

func jsoncSkipWS(s string, pos int) int {
	for pos < len(s) {
		switch {
		case s[pos] == ' ' || s[pos] == '\t' || s[pos] == '\n' || s[pos] == '\r':
			pos++
		case s[pos] == '/' && pos+1 < len(s) && s[pos+1] == '/':
			for pos < len(s) && s[pos] != '\n' {
				pos++
			}
		case s[pos] == '/' && pos+1 < len(s) && s[pos+1] == '*':
			pos += 2
			for pos < len(s) && !(s[pos] == '*' && pos+1 < len(s) && s[pos+1] == '/') {
				pos++
			}
			if pos < len(s) {
				pos += 2
			}
		default:
			return pos
		}
	}
	return pos
}

func scanJSONCValueEnd(s string, pos int) (int, bool) {
	pos = jsoncSkipWS(s, pos)
	if pos >= len(s) {
		return 0, false
	}
	c := s[pos]
	switch {
	case c == '"':
		return scanJSONStringEnd(s, pos)
	case c == '{' || c == '[':
		depth := 0
		for pos < len(s) {
			ch := s[pos]
			if ch == '"' {
				end, ok := scanJSONStringEnd(s, pos)
				if !ok {
					return 0, false
				}
				pos = end
				continue
			}
			if ch == '/' && pos+1 < len(s) && s[pos+1] == '/' {
				for pos < len(s) && s[pos] != '\n' {
					pos++
				}
				continue
			}
			if ch == '/' && pos+1 < len(s) && s[pos+1] == '*' {
				pos += 2
				closed := false
				for pos < len(s) {
					if s[pos] == '*' && pos+1 < len(s) && s[pos+1] == '/' {
						pos += 2
						closed = true
						break
					}
					pos++
				}
				if !closed {
					return 0, false
				}
				continue
			}
			if ch == '{' || ch == '[' {
				depth++
			}
			if ch == '}' || ch == ']' {
				depth--
				pos++
				if depth == 0 {
					return pos, true
				}
				continue
			}
			pos++
		}
		return 0, false
	default:
		start := pos
		for pos < len(s) {
			ch := s[pos]
			if ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r' || ch == ',' || ch == '}' || ch == ']' {
				break
			}
			if ch == '/' && pos+1 < len(s) && (s[pos+1] == '/' || s[pos+1] == '*') {
				break
			}
			pos++
		}
		if pos == start {
			return 0, false
		}
		return pos, true
	}
}

func findJSONCValueSpan(s string, keys []string) (int, int, bool) {
	pos := jsoncSkipWS(s, 0)
	for segIdx, key := range keys {
		pos = jsoncSkipWS(s, pos)
		if pos >= len(s) || s[pos] != '{' {
			return 0, 0, false
		}
		pos++
		pos = jsoncSkipWS(s, pos)
		if pos < len(s) && s[pos] == '}' {
			return 0, 0, false
		}
		foundStart, foundEnd := -1, -1
		for {
			pos = jsoncSkipWS(s, pos)
			if pos >= len(s) || s[pos] != '"' {
				return 0, 0, false
			}
			p := &jParser{s: s, pos: pos}
			kv, xerr := p.parseString()
			if xerr != nil {
				return 0, 0, false
			}
			keyStr := kv.(string)
			pos = p.pos
			pos = jsoncSkipWS(s, pos)
			if pos >= len(s) || s[pos] != ':' {
				return 0, 0, false
			}
			pos++
			pos = jsoncSkipWS(s, pos)
			vStart := pos
			vEnd, ok := scanJSONCValueEnd(s, vStart)
			if !ok {
				return 0, 0, false
			}
			if keyStr == key {
				foundStart, foundEnd = vStart, vEnd
			}
			pos = jsoncSkipWS(s, vEnd)
			if pos < len(s) && s[pos] == ',' {
				pos++
				pos = jsoncSkipWS(s, pos)
				if pos < len(s) && s[pos] == '}' {
					pos++
					break
				}
				continue
			}
			if pos < len(s) && s[pos] == '}' {
				pos++
				break
			}
			return 0, 0, false
		}
		if foundStart < 0 {
			return 0, 0, false
		}
		if segIdx == len(keys)-1 {
			return foundStart, foundEnd, true
		}
		pos = foundStart
	}
	return 0, 0, false
}

func jsonKeyExists(obj *JObj, keys []string) bool {
	curObj := obj
	for i, k := range keys {
		v, has := curObj.Get(k)
		if !has {
			return false
		}
		if i == len(keys)-1 {
			return true
		}
		no, ok := v.(*JObj)
		if !ok {
			return false
		}
		curObj = no
	}
	return len(keys) > 0
}

func candHexes(raw []byte, current string, enc fileEnc) []string {
	var out []string
	if raw != nil {
		out = append(out, sha256Hex(raw))
	}
	if b, ok := tryEncodeText(current, enc); ok {
		out = append(out, sha256Hex(b))
	}
	return out
}

func first12(cands []string) string {
	if len(cands) == 0 {
		return sha256Hex(nil)[:12]
	}
	return cands[0][:12]
}

// guardCore mirrors guard_hash_op (serve/batch style message).
func guardCore(path string, cands []string, expect interface{}) *xerr {
	if !pyTruthy(expect) {
		return nil
	}
	expStr := pyStr(expect)
	want := strings.ToLower(expStr)
	for _, hexv := range cands {
		if strings.HasPrefix(hexv, want) {
			return nil
		}
	}
	return opErr(fmt.Sprintf("hash guard failed for %s (expected %s, actual %s)",
		path, expStr, first12(cands)))
}

// cliGuard mirrors guard_hash (CLI style message text, without fail prefix).
func cliGuard(path string, cands []string, expect string) (string, bool) {
	if expect == "" {
		return "", false
	}
	want := strings.ToLower(expect)
	for _, hexv := range cands {
		if strings.HasPrefix(hexv, want) {
			return "", false
		}
	}
	return fmt.Sprintf("%s: hash guard failed (expected prefix %s, actual %s); file untouched",
		path, expect, first12(cands)), true
}

// guardCoreE is guardCore with lazy candidate hashing: no sha256 is computed
// when no hash guard was requested.
func guardCoreE(path string, raw []byte, current string, enc fileEnc, expect interface{}) *xerr {
	if !pyTruthy(expect) {
		return nil
	}
	return guardCore(path, candHexes(raw, current, enc), expect)
}

// cliGuardE is cliGuard with lazy candidate hashing (see guardCoreE).
func cliGuardE(path string, raw []byte, current string, enc fileEnc, expect string) (string, bool) {
	if expect == "" {
		return "", false
	}
	return cliGuard(path, candHexes(raw, current, enc), expect)
}

// ---- Core replace / json-set ----

func applyReplace(text, old, new, kind string, n int64, nl string) (string, int, *xerr) {
	oldN := toNL(old, nl)
	newN := toNL(new, nl)
	found := strings.Count(text, oldN)
	if !countOk(found, kind, n) {
		return "", found, valErr(fmt.Sprintf("expected %s, found %d", specRepr(kind, n), found))
	}
	return strings.ReplaceAll(text, oldN, newN), found, nil
}

// ---- Core regex (v6) ----

type replToken struct {
	kind  string // "lit", "group", "name"
	lit   string
	group int
	name  string
}

// regexUnsupportedConstruct names the first RE2-unsupported construct in
// pattern (outside character classes), or "" when none is found.
func regexUnsupportedConstruct(pattern string) string {
	inClass := false
	for i := 0; i < len(pattern); i++ {
		c := pattern[i]
		if c == '\\' && i+1 < len(pattern) {
			n := pattern[i+1]
			if !inClass && n >= '1' && n <= '9' {
				return fmt.Sprintf("backreference \\%c", n)
			}
			if !inClass && n == 'k' {
				return "backreference \\k"
			}
			i++
			continue
		}
		if c == '[' {
			inClass = true
		} else if c == ']' {
			inClass = false
		}
	}
	for _, tok := range []string{"(?<=", "(?<!", "(?=", "(?!", "(?>", "(?P="} {
		if strings.Contains(pattern, tok) {
			if tok == "(?P=" {
				return "backreference (?P=name)"
			}
			return tok
		}
	}
	return ""
}

// compileRegexRE compiles pattern for RE2, refusing unsupported constructs
// with an "unsupported regex construct: NAME" error.
var regexCacheMu sync.Mutex
var regexCache = map[string]*regexp.Regexp{}

// compileRegexCached compiles with a small bounded cache; patterns repeat
// across batch/serve ops and RE2 compilation dominates tiny regex ops.
func compileRegexCached(pattern string) (*regexp.Regexp, error) {
	regexCacheMu.Lock()
	defer regexCacheMu.Unlock()
	if rx, ok := regexCache[pattern]; ok {
		return rx, nil
	}
	rx, err := regexp.Compile(pattern)
	if err != nil {
		return nil, err
	}
	if len(regexCache) >= 128 {
		regexCache = map[string]*regexp.Regexp{}
	}
	regexCache[pattern] = rx
	return rx, nil
}

func compileRegexRE(pattern string) (*regexp.Regexp, *xerr) {
	if name := regexUnsupportedConstruct(pattern); name != "" {
		return nil, opErr("unsupported regex construct: " + name)
	}
	rx, err := compileRegexCached(pattern)
	if err != nil {
		msg := strings.TrimPrefix(err.Error(), "error parsing regexp: ")
		return nil, opErr("unsupported regex construct: " + msg)
	}
	return rx, nil
}

// parseReplTokens validates a replacement string against rx and splits it
// into literal/group tokens. Supported: \\, \1..\9, \g<name>, \g<N>.
func parseReplTokens(repl string, rx *regexp.Regexp) ([]replToken, *xerr) {
	var tokens []replToken
	var lit strings.Builder
	flush := func() {
		if lit.Len() > 0 {
			tokens = append(tokens, replToken{kind: "lit", lit: lit.String()})
			lit.Reset()
		}
	}
	names := rx.SubexpNames()
	ngroups := rx.NumSubexp()
	i := 0
	for i < len(repl) {
		c := repl[i]
		if c != '\\' {
			lit.WriteByte(c)
			i++
			continue
		}
		if i+1 >= len(repl) {
			return nil, opErr("unsupported regex construct: trailing backslash")
		}
		nxt := repl[i+1]
		switch {
		case nxt == '\\':
			lit.WriteByte('\\')
			i += 2
		case nxt >= '1' && nxt <= '9':
			g := int(nxt - '0')
			if g > ngroups {
				return nil, opErr(fmt.Sprintf("unsupported regex construct: \\%d", g))
			}
			flush()
			tokens = append(tokens, replToken{kind: "group", group: g})
			i += 2
		case nxt == 'g':
			if i+2 >= len(repl) || repl[i+2] != '<' {
				return nil, opErr("unsupported regex construct: \\g")
			}
			j := strings.IndexByte(repl[i+3:], '>')
			if j < 0 {
				return nil, opErr("unsupported regex construct: \\g<")
			}
			name := repl[i+3 : i+3+j]
			isDigits := len(name) > 0
			for k := 0; k < len(name); k++ {
				if name[k] < '0' || name[k] > '9' {
					isDigits = false
					break
				}
			}
			if isDigits {
				g, _ := strconv.Atoi(name)
				if g > ngroups {
					return nil, opErr(fmt.Sprintf("unsupported regex construct: \\g<%s>", name))
				}
				flush()
				tokens = append(tokens, replToken{kind: "group", group: g})
			} else {
				found := false
				for _, nm := range names {
					if nm == name && name != "" {
						found = true
						break
					}
				}
				if !found {
					return nil, opErr(fmt.Sprintf("unsupported regex construct: \\g<%s>", name))
				}
				flush()
				tokens = append(tokens, replToken{kind: "name", name: name})
			}
			i = i + 3 + j + 1
		default:
			return nil, opErr(fmt.Sprintf("unsupported regex construct: \\%c", nxt))
		}
	}
	flush()
	return tokens, nil
}

// applyRegex mirrors the Python apply_regex: count guard over matches,
// REPL group refs expanded from each match.
func applyRegex(text, pattern, repl, kind string, n int64, nl string) (string, int, *xerr) {
	if pattern == "" {
		return "", 0, opErr("regex: pattern must not be empty")
	}
	pat := toNL(pattern, nl)
	replT := toNL(repl, nl)
	rx, cerr := compileRegexRE(pat)
	if cerr != nil {
		return "", 0, cerr
	}
	tokens, terr := parseReplTokens(replT, rx)
	if terr != nil {
		return "", 0, terr
	}
	matches := rx.FindAllStringSubmatchIndex(text, -1)
	found := len(matches)
	if !countOk(found, kind, n) {
		want := ""
		switch kind {
		case "any":
			want = "any"
		case "min":
			want = fmt.Sprintf(">=%d", n)
		default:
			want = strconv.FormatInt(n, 10)
		}
		return "", found, opErr(fmt.Sprintf("count guard failed (expected %s, found %d)", want, found))
	}
	nameIdx := map[string]int{}
	for gi, nm := range rx.SubexpNames() {
		if nm != "" {
			if _, ok := nameIdx[nm]; !ok {
				nameIdx[nm] = gi
			}
		}
	}
	var sb strings.Builder
	last := 0
	for _, m := range matches {
		sb.WriteString(text[last:m[0]])
		for _, tok := range tokens {
			switch tok.kind {
			case "lit":
				sb.WriteString(tok.lit)
			case "group":
				if m[2*tok.group] >= 0 {
					sb.WriteString(text[m[2*tok.group]:m[2*tok.group+1]])
				}
			case "name":
				gi := nameIdx[tok.name]
				if m[2*gi] >= 0 {
					sb.WriteString(text[m[2*gi]:m[2*gi+1]])
				}
			}
		}
		last = m[1]
	}
	sb.WriteString(text[last:])
	return sb.String(), found, nil
}

func isAutoInt(s string) bool {
	if s == "" {
		return false
	}
	i := 0
	if s[0] == '+' || s[0] == '-' {
		i = 1
		if len(s) == 1 {
			return false
		}
	}
	for ; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return true
}

func isAutoFloat(s string) bool {
	low := strings.ToLower(s)
	if !strings.Contains(s, ".") && !strings.Contains(low, "e") {
		return false
	}
	i := 0
	if i < len(s) && (s[i] == '+' || s[i] == '-') {
		i++
	}
	intDigits := 0
	for i < len(s) && s[i] >= '0' && s[i] <= '9' {
		i++
		intDigits++
	}
	hasDot := false
	fracDigits := 0
	if i < len(s) && s[i] == '.' {
		hasDot = true
		i++
		for i < len(s) && s[i] >= '0' && s[i] <= '9' {
			i++
			fracDigits++
		}
	}
	if hasDot {
		if intDigits == 0 && fracDigits == 0 {
			return false
		}
	} else if intDigits == 0 {
		return false
	}
	if i < len(s) && (s[i] == 'e' || s[i] == 'E') {
		i++
		if i < len(s) && (s[i] == '+' || s[i] == '-') {
			i++
		}
		expDigits := 0
		for i < len(s) && s[i] >= '0' && s[i] <= '9' {
			i++
			expDigits++
		}
		if expDigits == 0 {
			return false
		}
	}
	return i == len(s)
}

// parseValuePy mirrors incumbent parse_value.
func parseValuePy(v interface{}, typeV interface{}) (interface{}, *xerr) {
	typeName, _ := typeV.(string)
	if s, isStr := v.(string); isStr {
		if typeName == "str" {
			return s, nil
		}
		low := strings.ToLower(s)
		if typeName == "bool" {
			if low == "true" || low == "1" {
				return true, nil
			}
			if low == "false" || low == "0" {
				return false, nil
			}
			return nil, opErr(fmt.Sprintf("invalid bool value %s", pyReprStr(s)))
		}
		if typeName == "int" {
			cs, ok := pyParseInt(s)
			if !ok {
				return nil, valErr(intLitMsg(s))
			}
			return JNum(cs), nil
		}
		if typeName == "float" {
			f, ok := pyParseFloat(s)
			if !ok {
				return nil, valErr(floatConvMsg(s))
			}
			return JNum(pyReprFloat(f)), nil
		}
		if low == "true" {
			return true, nil
		}
		if low == "false" {
			return false, nil
		}
		if low == "null" {
			return nil, nil
		}
		if isAutoInt(s) {
			cs, ok := pyParseInt(s)
			if !ok {
				return nil, valErr(intLitMsg(s))
			}
			return JNum(cs), nil
		}
		if isAutoFloat(s) {
			f, ok := pyParseFloat(s)
			if !ok {
				return nil, valErr(floatConvMsg(s))
			}
			return JNum(pyReprFloat(f)), nil
		}
		return s, nil
	}
	if typeName == "str" {
		if b, ok := v.(bool); ok {
			if b {
				return "true", nil
			}
			return "false", nil
		}
		if v == nil {
			return "null", nil
		}
		return pyStr(v), nil
	}
	if typeName == "int" {
		n, err := pyIntValue(v)
		if err != nil {
			return nil, err
		}
		return JNum(strconv.FormatInt(n, 10)), nil
	}
	if typeName == "float" {
		f, err := pyFloatValue(v)
		if err != nil {
			return nil, err
		}
		return JNum(pyReprFloat(f)), nil
	}
	if typeName == "bool" {
		return pyTruthy(v), nil
	}
	return v, nil
}

func encCompactStrict(v interface{}) string {
	switch t := v.(type) {
	case nil:
		return "null"
	case bool:
		if t {
			return "true"
		}
		return "false"
	case string:
		return pyEncStr(t)
	case JNum:
		return string(t)
	case JArr:
		parts := make([]string, len(t))
		for i, el := range t {
			parts[i] = encCompactStrict(el)
		}
		return "[" + strings.Join(parts, ",") + "]"
	case *JObj:
		parts := make([]string, len(t.M))
		for i, m := range t.M {
			parts[i] = pyEncStr(m.K) + ":" + encCompactStrict(m.V)
		}
		return "{" + strings.Join(parts, ",") + "}"
	}
	return "null"
}

func jsonSkipWS(s string, pos int) int {
	for pos < len(s) {
		switch s[pos] {
		case ' ', '\t', '\n', '\r':
			pos++
		default:
			return pos
		}
	}
	return pos
}

func scanJSONStringEnd(s string, pos int) (int, bool) {
	pos++
	for pos < len(s) {
		c := s[pos]
		if c == '\\' {
			pos += 2
			continue
		}
		if c == '"' {
			return pos + 1, true
		}
		pos++
	}
	return 0, false
}

func scanJSONValueEnd(s string, pos int) (int, bool) {
	pos = jsonSkipWS(s, pos)
	if pos >= len(s) {
		return 0, false
	}
	c := s[pos]
	switch {
	case c == '"':
		return scanJSONStringEnd(s, pos)
	case c == '{' || c == '[':
		depth := 0
		for pos < len(s) {
			ch := s[pos]
			if ch == '"' {
				end, ok := scanJSONStringEnd(s, pos)
				if !ok {
					return 0, false
				}
				pos = end
				continue
			}
			if ch == '{' || ch == '[' {
				depth++
			}
			if ch == '}' || ch == ']' {
				depth--
				pos++
				if depth == 0 {
					return pos, true
				}
				continue
			}
			pos++
		}
		return 0, false
	default:
		start := pos
		for pos < len(s) {
			ch := s[pos]
			if ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r' || ch == ',' || ch == '}' || ch == ']' {
				break
			}
			pos++
		}
		if pos == start {
			return 0, false
		}
		return pos, true
	}
}

func findJSONValueSpan(s string, keys []string) (int, int, bool) {
	pos := jsonSkipWS(s, 0)
	for segIdx, key := range keys {
		pos = jsonSkipWS(s, pos)
		if pos >= len(s) || s[pos] != '{' {
			return 0, 0, false
		}
		pos++
		pos = jsonSkipWS(s, pos)
		if pos < len(s) && s[pos] == '}' {
			return 0, 0, false
		}
		foundStart, foundEnd := -1, -1
		for {
			pos = jsonSkipWS(s, pos)
			if pos >= len(s) || s[pos] != '"' {
				return 0, 0, false
			}
			p := &jParser{s: s, pos: pos}
			kv, xerr := p.parseString()
			if xerr != nil {
				return 0, 0, false
			}
			keyStr := kv.(string)
			pos = p.pos
			pos = jsonSkipWS(s, pos)
			if pos >= len(s) || s[pos] != ':' {
				return 0, 0, false
			}
			pos++
			pos = jsonSkipWS(s, pos)
			vStart := pos
			vEnd, ok := scanJSONValueEnd(s, vStart)
			if !ok {
				return 0, 0, false
			}
			if keyStr == key {
				foundStart, foundEnd = vStart, vEnd
			}
			pos = jsonSkipWS(s, vEnd)
			if pos < len(s) && s[pos] == ',' {
				pos++
				continue
			}
			if pos < len(s) && s[pos] == '}' {
				pos++
				break
			}
			return 0, 0, false
		}
		if foundStart < 0 {
			return 0, 0, false
		}
		if segIdx == len(keys)-1 {
			return foundStart, foundEnd, true
		}
		pos = foundStart
	}
	return 0, 0, false
}

func applyJSONSet(text string, keyV, valueV, typeV interface{}) (string, *xerr) {
	nl := dominantNL(text)
	objV, jerr := parseJSONDoc(text)
	if jerr != nil {
		stripped := stripJSONC(text)
		objV2, jerr2 := parseJSONDoc(stripped)
		if jerr2 != nil {
			return "", jerr
		}
		obj2, ok2 := objV2.(*JObj)
		if !ok2 {
			return "", valErr("top level is not a JSON object")
		}
		parsed2, verr2 := parseValuePy(valueV, typeV)
		if verr2 != nil {
			return "", verr2
		}
		keys2 := strings.Split(pyStr(keyV), ".")
		if !jsonKeyExists(obj2, keys2) {
			return "", opErr(fmt.Sprintf("cannot create key %s in JSONC file (comments would be lost)", pyReprStr(pyStr(keyV))))
		}
		if start, end, found := findJSONCValueSpan(text, keys2); found {
			return text[:start] + encCompactStrict(parsed2) + text[end:], nil
		}
		return "", opErr(fmt.Sprintf("cannot locate key %s in JSONC file", pyReprStr(pyStr(keyV))))
	}
	obj, ok := objV.(*JObj)
	if !ok {
		return "", valErr("top level is not a JSON object")
	}
	parsed, verr := parseValuePy(valueV, typeV)
	if verr != nil {
		return "", verr
	}
	keys := strings.Split(pyStr(keyV), ".")
	exists := jsonKeyExists(obj, keys)
	if exists {
		if start, end, found := findJSONValueSpan(text, keys); found {
			return text[:start] + encCompactStrict(parsed) + text[end:], nil
		}
	}
	cur := obj
	for _, k := range keys[:len(keys)-1] {
		var nxt *JObj
		if nv, exists2 := cur.Get(k); exists2 {
			if no, ok2 := nv.(*JObj); ok2 {
				nxt = no
			}
		}
		if nxt == nil {
			nxt = &JObj{}
			cur.Set(k, nxt)
		}
		cur = nxt
	}
	cur.Set(keys[len(keys)-1], parsed)
	out := dumpsIndent2(obj) + "\n"
	return toNL(out, nl), nil
}

// ---- TOML / ENV surgical set ----

type textLine struct {
	start   int
	content string
	term    string
}

func splitTextLines(text string) []textLine {
	if text == "" {
		return nil
	}
	var lines []textLine
	i := 0
	for i < len(text) {
		j := strings.IndexByte(text[i:], '\n')
		if j < 0 {
			lines = append(lines, textLine{i, text[i:], ""})
			break
		}
		end := i + j
		contentEnd := end
		term := "\n"
		if contentEnd > i && text[contentEnd-1] == '\r' {
			contentEnd--
			term = "\r\n"
		}
		lines = append(lines, textLine{i, text[i:contentEnd], term})
		i = end + 1
	}
	return lines
}

func equalSegs(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func isBareKeyChar(c byte) bool {
	return (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-'
}

func isBareSafeKey(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		if !isBareKeyChar(s[i]) {
			return false
		}
	}
	return true
}

func tomlBasicQuote(s string) string {
	var sb strings.Builder
	sb.WriteByte('"')
	for _, r := range s {
		switch r {
		case '"':
			sb.WriteString(`\"`)
		case '\\':
			sb.WriteString(`\\`)
		case '\n':
			sb.WriteString(`\n`)
		case '\r':
			sb.WriteString(`\r`)
		case '\t':
			sb.WriteString(`\t`)
		case '\b':
			sb.WriteString(`\b`)
		case '\f':
			sb.WriteString(`\f`)
		default:
			if r < 0x20 || r == 0x7f {
				fmt.Fprintf(&sb, `\u%04X`, r)
			} else {
				sb.WriteRune(r)
			}
		}
	}
	sb.WriteByte('"')
	return sb.String()
}

func tomlQuoteSeg(s string) string {
	if isBareSafeKey(s) {
		return s
	}
	return tomlBasicQuote(s)
}

func parseTOMLDottedKey(s string) ([]string, bool) {
	var segs []string
	i := 0
	skipWS := func() {
		for i < len(s) && (s[i] == ' ' || s[i] == '\t') {
			i++
		}
	}
	for {
		skipWS()
		if i >= len(s) {
			return nil, false
		}
		var seg string
		c := s[i]
		if c == '"' {
			i++
			var sb strings.Builder
			closed := false
			for i < len(s) {
				ch := s[i]
				if ch == '\\' && i+1 < len(s) {
					e := s[i+1]
					switch e {
					case '"':
						sb.WriteByte('"')
					case '\\':
						sb.WriteByte('\\')
					case 'n':
						sb.WriteByte('\n')
					case 'r':
						sb.WriteByte('\r')
					case 't':
						sb.WriteByte('\t')
					case 'b':
						sb.WriteByte('\b')
					case 'f':
						sb.WriteByte('\f')
					case 'u':
						if i+5 < len(s) {
							if v, err := strconv.ParseInt(s[i+2:i+6], 16, 32); err == nil {
								sb.WriteRune(rune(v))
								i += 4
							} else {
								sb.WriteByte(e)
							}
						} else {
							sb.WriteByte(e)
						}
					case 'U':
						if i+9 < len(s) {
							if v, err := strconv.ParseInt(s[i+2:i+10], 16, 32); err == nil {
								sb.WriteRune(rune(v))
								i += 8
							} else {
								sb.WriteByte(e)
							}
						} else {
							sb.WriteByte(e)
						}
					default:
						sb.WriteByte(e)
					}
					i += 2
					continue
				}
				if ch == '"' {
					closed = true
					i++
					break
				}
				sb.WriteByte(ch)
				i++
			}
			if !closed {
				return nil, false
			}
			seg = sb.String()
		} else if c == '\'' {
			j := strings.IndexByte(s[i+1:], '\'')
			if j < 0 {
				return nil, false
			}
			seg = s[i+1 : i+1+j]
			i = i + 1 + j + 1
		} else {
			start := i
			for i < len(s) && s[i] != '.' {
				if s[i] == '#' || s[i] == '=' || s[i] == '[' || s[i] == ']' {
					return nil, false
				}
				i++
			}
			seg = strings.TrimSpace(s[start:i])
			if seg == "" || strings.ContainsAny(seg, "\"'") {
				return nil, false
			}
		}
		segs = append(segs, seg)
		skipWS()
		if i >= len(s) {
			break
		}
		if s[i] != '.' {
			return nil, false
		}
		i++
	}
	if len(segs) == 0 {
		return nil, false
	}
	return segs, true
}

func tomlSerialize(v interface{}) (string, *xerr) {
	switch t := v.(type) {
	case nil:
		return "", opErr("toml-set: null value is not supported")
	case bool:
		if t {
			return "true", nil
		}
		return "false", nil
	case string:
		return tomlBasicQuote(t), nil
	case JNum:
		s := string(t)
		switch s {
		case "NaN":
			return "nan", nil
		case "Infinity":
			return "inf", nil
		case "-Infinity":
			return "-inf", nil
		}
		return s, nil
	case JArr:
		parts := make([]string, len(t))
		for i, el := range t {
			sv, serr := tomlSerialize(el)
			if serr != nil {
				return "", serr
			}
			parts[i] = sv
		}
		return "[" + strings.Join(parts, ", ") + "]", nil
	case *JObj:
		parts := make([]string, len(t.M))
		for i, m := range t.M {
			sv, serr := tomlSerialize(m.V)
			if serr != nil {
				return "", serr
			}
			parts[i] = tomlQuoteSeg(m.K) + " = " + sv
		}
		return "{" + strings.Join(parts, ", ") + "}", nil
	}
	return tomlBasicQuote(pyStr(v)), nil
}

func parseTOMLHeader(content string) ([]string, bool, bool) {
	t := strings.TrimLeft(content, " \t")
	if !strings.HasPrefix(t, "[") {
		return nil, false, false
	}
	isArray := strings.HasPrefix(t, "[[")
	innerStart := 1
	if isArray {
		innerStart = 2
	}
	inBasic := false
	inLiteral := false
	for i := innerStart; i < len(t); i++ {
		c := t[i]
		if inBasic {
			if c == '\\' {
				i++
				continue
			}
			if c == '"' {
				inBasic = false
			}
			continue
		}
		if inLiteral {
			if c == '\'' {
				inLiteral = false
			}
			continue
		}
		if c == '"' {
			inBasic = true
			continue
		}
		if c == '\'' {
			inLiteral = true
			continue
		}
		if c == '#' {
			return nil, false, false
		}
		if isArray {
			if c == ']' && i+1 < len(t) && t[i+1] == ']' {
				inner := t[innerStart:i]
				rest := strings.TrimSpace(t[i+2:])
				if rest != "" && !strings.HasPrefix(rest, "#") {
					return nil, false, false
				}
				segs, ok := parseTOMLDottedKey(inner)
				if !ok {
					return nil, false, false
				}
				return segs, true, true
			}
		} else if c == ']' {
			inner := t[innerStart:i]
			rest := strings.TrimSpace(t[i+1:])
			if rest != "" && !strings.HasPrefix(rest, "#") {
				return nil, false, false
			}
			segs, ok := parseTOMLDottedKey(inner)
			if !ok {
				return nil, false, false
			}
			return segs, false, true
		}
	}
	return nil, false, false
}

func tomlLineEq(content string) int {
	inBasic := false
	inLiteral := false
	for i := 0; i < len(content); i++ {
		c := content[i]
		if inBasic {
			if c == '\\' {
				i++
				continue
			}
			if c == '"' {
				inBasic = false
			}
			continue
		}
		if inLiteral {
			if c == '\'' {
				inLiteral = false
			}
			continue
		}
		if c == '"' {
			inBasic = true
			continue
		}
		if c == '\'' {
			inLiteral = true
			continue
		}
		if c == '#' {
			return -1
		}
		if c == '=' {
			return i
		}
	}
	return -1
}

func tomlValueSpan(text string, eqAbs int) (int, int, *xerr) {
	vStart := eqAbs + 1
	for vStart < len(text) && (text[vStart] == ' ' || text[vStart] == '\t') {
		vStart++
	}
	depth := 0
	inBasic := false
	inLiteral := false
	vEnd := vStart
	i := vStart
	for i < len(text) {
		c := text[i]
		if inBasic {
			if c == '\\' {
				i += 2
				if i > len(text) {
					i = len(text)
				}
				vEnd = i
				continue
			}
			if c == '"' {
				inBasic = false
			}
			i++
			vEnd = i
			continue
		}
		if inLiteral {
			if c == '\'' {
				inLiteral = false
			}
			i++
			vEnd = i
			continue
		}
		if c == '#' {
			if depth == 0 {
				break
			}
			for i < len(text) && text[i] != '\n' {
				i++
			}
			continue
		}
		if c == '"' {
			inBasic = true
			i++
			vEnd = i
			continue
		}
		if c == '\'' {
			inLiteral = true
			i++
			vEnd = i
			continue
		}
		if c == '[' || c == '{' {
			depth++
			i++
			vEnd = i
			continue
		}
		if c == ']' || c == '}' {
			depth--
			i++
			vEnd = i
			continue
		}
		if c == '\n' {
			if depth == 0 {
				break
			}
			i++
			continue
		}
		if c == ' ' || c == '\t' || c == '\r' {
			i++
			continue
		}
		i++
		vEnd = i
	}
	if depth > 0 || inBasic || inLiteral {
		return 0, 0, opErr("toml-set: unterminated value")
	}
	return vStart, vEnd, nil
}

type tomlSection struct {
	headerLine int
	startLine  int
	endLine    int
	segs       []string
	isArray    bool
	hasHeader  bool
}

func applyTOMLSet(text string, keyV, valueV, typeV interface{}) (string, *xerr) {
	keyStr := pyStr(keyV)
	keys, ok := parseTOMLDottedKey(keyStr)
	if !ok || len(keys) == 0 {
		return "", opErr(fmt.Sprintf("toml-set: invalid key %s", pyReprStr(keyStr)))
	}
	parsed, verr := parseValuePy(valueV, typeV)
	if verr != nil {
		return "", verr
	}
	serialized, serr := tomlSerialize(parsed)
	if serr != nil {
		return "", serr
	}
	fileNL := dominantNL(text)
	lines := splitTextLines(text)
	type hdr struct {
		line    int
		segs    []string
		isArray bool
	}
	var headers []hdr
	for idx, ln := range lines {
		if segs, isArr, isHdr := parseTOMLHeader(ln.content); isHdr {
			headers = append(headers, hdr{idx, segs, isArr})
		}
	}
	var sections []tomlSection
	firstHdr := len(lines)
	if len(headers) > 0 {
		firstHdr = headers[0].line
	}
	sections = append(sections, tomlSection{headerLine: -1, startLine: 0, endLine: firstHdr, segs: []string{}, isArray: false, hasHeader: false})
	for hi, h := range headers {
		end := len(lines)
		if hi+1 < len(headers) {
			end = headers[hi+1].line
		}
		sections = append(sections, tomlSection{headerLine: h.line, startLine: h.line + 1, endLine: end, segs: h.segs, isArray: h.isArray, hasHeader: true})
	}
	sectionSegs := keys[:len(keys)-1]
	finalKey := keys[len(keys)-1]
	findLine := func(sec tomlSection, want []string) (int, int, bool) {
		for li := sec.startLine; li < sec.endLine && li < len(lines); li++ {
			content := lines[li].content
			trimmed := strings.TrimSpace(content)
			if trimmed == "" || strings.HasPrefix(trimmed, "#") || strings.HasPrefix(trimmed, "[") {
				continue
			}
			eq := tomlLineEq(content)
			if eq < 0 {
				continue
			}
			keySegs, kok := parseTOMLDottedKey(content[:eq])
			if !kok {
				continue
			}
			if equalSegs(keySegs, want) {
				return li, eq, true
			}
		}
		return 0, 0, false
	}
	replaceAt := func(li, eqInContent int) (string, *xerr) {
		eqAbs := lines[li].start + eqInContent
		vStart, vEnd, verr2 := tomlValueSpan(text, eqAbs)
		if verr2 != nil {
			return "", verr2
		}
		return text[:vStart] + serialized + text[vEnd:], nil
	}
	var matched *tomlSection
	for i := range sections {
		sec := &sections[i]
		if len(sectionSegs) == 0 {
			if !sec.hasHeader {
				matched = sec
				break
			}
			continue
		}
		if sec.hasHeader && equalSegs(sec.segs, sectionSegs) {
			if sec.isArray {
				return "", opErr(fmt.Sprintf("toml-set: section %s is an array of tables (unsupported)", strings.Join(sectionSegs, ".")))
			}
			matched = sec
			break
		}
	}
	if matched != nil {
		if li, eq, found := findLine(*matched, []string{finalKey}); found {
			return replaceAt(li, eq)
		}
	}
	for _, sec := range sections {
		if len(sec.segs) > len(keys) {
			continue
		}
		if !equalSegs(keys[:len(sec.segs)], sec.segs) {
			continue
		}
		want := keys[len(sec.segs):]
		if len(want) == 0 {
			continue
		}
		if li, eq, found := findLine(sec, want); found {
			if sec.isArray {
				return "", opErr(fmt.Sprintf("toml-set: section %s is an array of tables (unsupported)", strings.Join(sec.segs, ".")))
			}
			return replaceAt(li, eq)
		}
	}
	keyLine := tomlQuoteSeg(finalKey) + " = " + serialized
	if matched != nil {
		insertPos := len(text)
		if matched.endLine < len(lines) {
			insertPos = lines[matched.endLine].start
		}
		if insertPos < len(text) {
			return text[:insertPos] + keyLine + fileNL + text[insertPos:], nil
		}
		if text != "" && !strings.HasSuffix(text, "\n") {
			return text + fileNL + keyLine + fileNL, nil
		}
		return text + keyLine + fileNL, nil
	}
	hdrParts := make([]string, len(sectionSegs))
	for i, sg := range sectionSegs {
		hdrParts[i] = tomlQuoteSeg(sg)
	}
	res := text
	if res != "" && !strings.HasSuffix(res, "\n") {
		res += fileNL
	}
	res += "[" + strings.Join(hdrParts, ".") + "]" + fileNL + keyLine + fileNL
	return res, nil
}

func envScalarString(v interface{}) string {
	switch t := v.(type) {
	case nil:
		return "null"
	case bool:
		if t {
			return "true"
		}
		return "false"
	case string:
		return t
	case JNum:
		return string(t)
	default:
		return encCompactStrict(v)
	}
}

func envSerializeValue(s string) string {
	if !strings.ContainsAny(s, " \t#\"'") {
		return s
	}
	esc := strings.ReplaceAll(s, "\\", "\\\\")
	esc = strings.ReplaceAll(esc, "\"", "\\\"")
	return "\"" + esc + "\""
}

func applyEnvSet(text string, keyV, valueV, typeV interface{}) (string, *xerr) {
	key := pyStr(keyV)
	valid := len(key) > 0
	if valid {
		for i := 0; i < len(key); i++ {
			c := key[i]
			okc := (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || c == '_'
			if i > 0 {
				okc = okc || (c >= '0' && c <= '9')
			}
			if !okc {
				valid = false
				break
			}
		}
	}
	if !valid {
		return "", opErr(fmt.Sprintf("env-set: invalid variable name %s", pyReprStr(key)))
	}
	var sval string
	typeName, _ := typeV.(string)
	if s, isStr := valueV.(string); isStr && (typeName == "" || typeName == "auto" || typeName == "str") {
		sval = s
	} else {
		parsed, verr := parseValuePy(valueV, typeV)
		if verr != nil {
			return "", verr
		}
		sval = envScalarString(parsed)
	}
	if strings.ContainsAny(sval, "\n\r") {
		return "", opErr("env-set: value contains a newline")
	}
	serialized := envSerializeValue(sval)
	fileNL := dominantNL(text)
	lines := splitTextLines(text)
	for _, ln := range lines {
		content := ln.content
		pos := 0
		if strings.HasPrefix(content, "export ") {
			pos = len("export")
			for pos < len(content) && content[pos] == ' ' {
				pos++
			}
		}
		if !strings.HasPrefix(content[pos:], key) {
			continue
		}
		j := pos + len(key)
		for j < len(content) && content[j] == ' ' {
			j++
		}
		if j >= len(content) || content[j] != '=' {
			continue
		}
		eq := j
		insertPos := eq + 1
		for insertPos < len(content) && (content[insertPos] == ' ' || content[insertPos] == '\t') {
			insertPos++
		}
		valueEnd := insertPos
		if insertPos < len(content) && content[insertPos] == '"' {
			i := insertPos + 1
			valueEnd = len(content)
			for i < len(content) {
				if content[i] == '\\' {
					i += 2
					continue
				}
				if content[i] == '"' {
					valueEnd = i + 1
					break
				}
				i++
			}
		} else if insertPos < len(content) && content[insertPos] == '\'' {
			idx := strings.IndexByte(content[insertPos+1:], '\'')
			if idx < 0 {
				valueEnd = len(content)
			} else {
				valueEnd = insertPos + 1 + idx + 1
			}
		} else {
			i := insertPos
			valueEnd = insertPos
			for i < len(content) {
				c := content[i]
				if c == '#' && i > insertPos && (content[i-1] == ' ' || content[i-1] == '\t') {
					break
				}
				if c == ' ' || c == '\t' {
					i++
					continue
				}
				i++
				valueEnd = i
			}
		}
		newContent := content[:insertPos] + serialized + content[valueEnd:]
		return text[:ln.start] + newContent + text[ln.start+len(content):], nil
	}
	res := text
	if res != "" && !strings.HasSuffix(res, "\n") {
		res += fileNL
	}
	res += key + "=" + serialized + fileNL
	return res, nil
}

// ---- Slice helpers with Python semantics ----

func pySlice(ls []string, start, end int64) []string {
	L := int64(len(ls))
	if end < 0 {
		end += L
	}
	if start < 0 {
		start += L
	}
	if start < 0 {
		start = 0
	}
	if end < 0 {
		end = 0
	}
	if start > L {
		start = L
	}
	if end > L {
		end = L
	}
	if start >= end {
		return nil
	}
	return ls[start:end]
}

func linesRangeStr(s string, lineCount int) (int64, int64, *xerr) {
	idx := strings.Index(s, "-")
	a, b := s, ""
	if idx >= 0 {
		a = s[:idx]
		b = s[idx+1:]
	}
	start := int64(1)
	if strings.TrimSpace(a) != "" {
		cs, ok := pyParseInt(a)
		if !ok {
			return 0, 0, valErr(intLitMsg(a))
		}
		start = clampParseInt64(cs)
		if start < 1 {
			start = 1
		}
	}
	end := int64(lineCount)
	if strings.TrimSpace(b) != "" {
		cs, ok := pyParseInt(b)
		if !ok {
			return 0, 0, valErr(intLitMsg(b))
		}
		end = clampParseInt64(cs)
	}
	return start - 1, end, nil
}

func linesRange(linesV interface{}, lineCount int) (int64, int64, *xerr) {
	if s, ok := linesV.(string); ok {
		return linesRangeStr(s, lineCount)
	}
	if arr, ok := linesV.(JArr); ok && len(arr) > 0 {
		start := int64(1)
		if arr[0] != nil {
			av, err := pyIntValue(arr[0])
			if err != nil {
				return 0, 0, err
			}
			start = av
			if start < 1 {
				start = 1
			}
		}
		end := int64(lineCount)
		if len(arr) > 1 && arr[1] != nil {
			bv, err := pyIntValue(arr[1])
			if err != nil {
				return 0, 0, err
			}
			end = bv
		}
		return start - 1, end, nil
	}
	return linesRangeStr(pyStr(linesV), lineCount)
}

func hasNUL(b []byte) bool { return bytes.IndexByte(b, 0) >= 0 }

func truncRunes(s string, n int) string {
	c := utf8.RuneCountInString(s)
	if c <= n {
		return s
	}
	r := []rune(s)
	if len(r) > n {
		r = r[:n]
	}
	return string(r)
}

func elideLine(s string) string {
	if len(s) <= 200 {
		return s
	}
	r := []rune(s)
	if len(r) <= 200 {
		return s
	}
	return string(r[:200]) + fmt.Sprintf("...[+%d chars]", len(r)-200)
}

// ---- Core read / grep / hash / check ----

func coreRead(path string, headV, tailV, linesV interface{}, full bool) (string, *xerr) {
	if out, handled := streamCoreRead(path, headV, tailV, linesV, full); handled {
		return out, nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return "", osify(path, err)
	}
	text, _, derr := decodeStrict(path, raw)
	if derr != nil {
		return "", derr
	}
	return sliceReadText(text, headV, tailV, linesV, full)
}

// ---- Streaming windowed read (UTF-8 tier only) ----
//
// Windowed reads (head / positive lines range / tail) stream or seek so cost
// is proportional to the window, not the file. Any file outside the plain
// UTF-8 tier (UTF-16, Latin-1, binary) or with invalid UTF-8 inside the
// consumed bytes falls back to the whole-file path above, which reproduces
// the exact decoding tiers and errors. Invalid bytes located only after the
// requested window are not consumed (window-proportional cost).

type streamLineScanner struct {
	r         *bufio.Reader
	invalid   bool
	exhausted bool
}

// next returns the next line without its boundary, with the same boundary
// set as splitlinesPy. ok is false at end of input.
func (s *streamLineScanner) next() (string, bool) {
	if s.exhausted {
		return "", false
	}
	var buf []byte
	for {
		b, err := s.r.ReadByte()
		if err != nil {
			s.exhausted = true
			if len(buf) == 0 {
				return "", false
			}
			return string(buf), true
		}
		if b < 0x80 {
			switch b {
			case '\n', '\v', '\f', 0x1c, 0x1d, 0x1e:
				return string(buf), true
			case '\r':
				if nb, e2 := s.r.ReadByte(); e2 == nil && nb != '\n' {
					s.r.UnreadByte()
				}
				return string(buf), true
			default:
				buf = append(buf, b)
			}
			continue
		}
		s.r.UnreadByte()
		rn, size, rerr := s.r.ReadRune()
		if rerr != nil {
			s.exhausted = true
			if len(buf) == 0 {
				return "", false
			}
			return string(buf), true
		}
		if rn == utf8.RuneError && size == 1 {
			s.invalid = true
			return "", false
		}
		if rn == 0x85 || rn == 0x2028 || rn == 0x2029 {
			return string(buf), true
		}
		var tmp [utf8.UTFMax]byte
		m := utf8.EncodeRune(tmp[:], rn)
		buf = append(buf, tmp[:m]...)
	}
}

// streamHeaderOK reads the 8KB guard/sniff header and reports the BOM strip
// length when the file is plain UTF-8 tier with no NUL in the header.
// ok=false means the caller must fall back to the whole-file path.
func streamHeaderOK(f *os.File) (int64, bool) {
	hdr := make([]byte, 8192)
	n, _ := io.ReadFull(f, hdr)
	hdr = hdr[:n]
	if bytes.HasPrefix(hdr, utf16LEBOM) || bytes.HasPrefix(hdr, utf16BEBOM) {
		return 0, false
	}
	if bytes.IndexByte(hdr, 0) >= 0 {
		return 0, false
	}
	var strip int64
	body := hdr
	if bytes.HasPrefix(hdr, bomBytes) {
		body = hdr[len(bomBytes):]
		strip = int64(len(bomBytes))
	}
	if !utf8.Valid(body) {
		return 0, false
	}
	return strip, true
}

// streamLinesWindow parses a positive, fully-bounded lines window (1-based
// inclusive). ok=false means fall back (unbounded/negative/exotic forms).
func streamLinesWindow(linesV interface{}) (int64, int64, bool) {
	if s, ok := linesV.(string); ok {
		idx := strings.Index(s, "-")
		if idx < 0 {
			return 0, 0, false
		}
		aStr, bStr := s[:idx], s[idx+1:]
		if strings.TrimSpace(bStr) == "" {
			return 0, 0, false
		}
		start := int64(1)
		if strings.TrimSpace(aStr) != "" {
			cs, ok := pyParseInt(aStr)
			if !ok {
				return 0, 0, false
			}
			start = clampParseInt64(cs)
			if start < 1 {
				start = 1
			}
		}
		cs, ok := pyParseInt(bStr)
		if !ok {
			return 0, 0, false
		}
		end := clampParseInt64(cs)
		if end < 0 {
			return 0, 0, false
		}
		return start, end, true
	}
	if arr, ok := linesV.(JArr); ok && len(arr) >= 2 && arr[0] != nil && arr[1] != nil {
		av, err := pyIntValue(arr[0])
		if err != nil {
			return 0, 0, false
		}
		bv, err := pyIntValue(arr[1])
		if err != nil {
			return 0, 0, false
		}
		if av < 1 || bv < 0 {
			return 0, 0, false
		}
		return av, bv, true
	}
	return 0, 0, false
}

func streamTail(f *os.File, strip int64, n int64, full bool) (string, bool) {
	fi, err := f.Stat()
	if err != nil {
		return "", false
	}
	size := fi.Size()
	if size == 0 {
		return "", true
	}
	segStart := size
	var ls []string
	for {
		segStart -= 65536
		if segStart < 0 {
			segStart = 0
		}
		seg := make([]byte, size-segStart)
		if _, rerr := f.ReadAt(seg, segStart); rerr != nil {
			return "", false
		}
		body := seg
		if segStart == 0 && strip > 0 {
			body = seg[strip:]
		}
		if !utf8.Valid(body) {
			return "", false
		}
		ls = splitlinesPy(string(body))
		if segStart == 0 || int64(len(ls)) > n+1 {
			break
		}
	}
	if segStart > 0 {
		ls = ls[1:]
	}
	if int64(len(ls)) > n {
		ls = ls[int64(len(ls))-n:]
	}
	if len(ls) == 0 {
		return "", true
	}
	if !full {
		for i := range ls {
			ls[i] = elideLine(ls[i])
		}
	}
	return strings.Join(ls, "\n") + "\n", true
}

func streamCoreRead(path string, headV, tailV, linesV interface{}, full bool) (string, bool) {
	var start1, end1 int64
	tailMode := false
	var tailN int64
	if pyTruthy(linesV) {
		s, e, ok := streamLinesWindow(linesV)
		if !ok {
			return "", false
		}
		start1, end1 = s, e
	} else if headV != nil {
		h, herr := pyIntValue(headV)
		if herr != nil || h < 0 {
			return "", false
		}
		start1, end1 = 1, h
	} else if tailV != nil {
		n, terr := pyIntValue(tailV)
		if terr != nil || n <= 0 {
			return "", false
		}
		tailMode = true
		tailN = n
	} else {
		return "", false
	}
	f, err := os.Open(path)
	if err != nil {
		return "", false
	}
	defer f.Close()
	strip, ok := streamHeaderOK(f)
	if !ok {
		return "", false
	}
	if tailMode {
		return streamTail(f, strip, tailN, full)
	}
	if _, serr := f.Seek(strip, io.SeekStart); serr != nil {
		return "", false
	}
	if start1 > 1000 {
		if out, ok := streamReadWindowChunked(f, strip, start1, end1, full); ok {
			return out, true
		}
		if _, serr := f.Seek(strip, io.SeekStart); serr != nil {
			return "", false
		}
	}
	sc := &streamLineScanner{r: bufio.NewReaderSize(f, 32768)}
	var out []string
	for idx := int64(1); idx <= end1; idx++ {
		line, has := sc.next()
		if sc.invalid {
			return "", false
		}
		if !has {
			break
		}
		if idx >= start1 {
			out = append(out, line)
		}
	}
	if len(out) == 0 {
		return "", true
	}
	if !full {
		for i := range out {
			out[i] = elideLine(out[i])
		}
	}
	return strings.Join(out, "\n") + "\n", true
}

// scanPlain counts line breaks in seg and reports whether every byte is
// printable ASCII plus \n, \r and \t. Such bytes are valid UTF-8 and hold no
// exotic break, so windowed reads touching only them need no UTF-8 or
// break-class scan. A trailing \r counts as a break; callers carry the CRLF
// continuation across chunk boundaries.
func scanPlain(seg []byte) (int, bool) {
	breaks := 0
	i := 0
	n := len(seg)
	for i+8 <= n {
		w := binary.LittleEndian.Uint64(seg[i:])
		if w&0x8080808080808080 != 0 {
			return 0, false
		}
		if (w-0x2020202020202020)&^w&0x8080808080808080 == 0 {
			i += 8
			continue
		}
		for k := i; k < i+8; k++ {
			c := seg[k]
			if c < 0x20 {
				switch c {
				case '\n':
					if k == 0 || seg[k-1] != '\r' {
						breaks++
					}
				case '\r':
					breaks++
				case '\t':
				default:
					return 0, false
				}
			}
		}
		i += 8
	}
	for ; i < n; i++ {
		c := seg[i]
		if c >= 0x80 {
			return 0, false
		}
		if c < 0x20 {
			switch c {
			case '\n':
				if i == 0 || seg[i-1] != '\r' {
					breaks++
				}
			case '\r':
				breaks++
			case '\t':
			default:
				return 0, false
			}
		}
	}
	return breaks, true
}

func streamReadWindowChunked(f *os.File, strip, start1, end1 int64, full bool) (string, bool) {
	if _, err := f.Seek(strip, io.SeekStart); err != nil {
		return "", false
	}
	buf := make([]byte, 1<<20)
	skip := start1 - 1
	prevCR := false
	// Phase 1: scan forward to the start line without retaining bytes.
	for skip > 0 {
		n, rerr := f.Read(buf)
		if n > 0 {
			seg := buf[:n]
			if prevCR && seg[0] == '\n' {
				seg = seg[1:]
			}
			prevCR = false
			if len(seg) > 0 {
				cnt, ok := scanPlain(seg)
				if !ok {
					return "", false
				}
				if int64(cnt) >= skip {
					off := offsetAfterBreaksNL(seg, int(skip))
					if off == len(seg) && seg[len(seg)-1] == '\r' {
						// The matched break ends on CR at the chunk edge; a
						// following LF belongs to the same break.
						var one [1]byte
						m, _ := f.Read(one[:])
						if m == 1 && one[0] != '\n' {
							if _, serr := f.Seek(-1, io.SeekCurrent); serr != nil {
								return "", false
							}
						}
					} else if _, serr := f.Seek(-int64(len(seg)-off), io.SeekCurrent); serr != nil {
						return "", false
					}
					skip = 0
					break
				}
				skip -= int64(cnt)
				prevCR = seg[len(seg)-1] == '\r'
			}
		}
		if rerr != nil {
			if rerr == io.EOF {
				break
			}
			return "", false
		}
	}
	if skip > 0 {
		return "", true
	}
	// Phase 2: collect just the requested lines.
	want := end1 - start1 + 1
	if want <= 0 {
		return "", true
	}
	step := buf
	if len(step) > 65536 {
		step = step[:65536]
	}
	var win []byte
	var breaks int64
	prevCR = false
	for breaks < want {
		n, rerr := f.Read(step)
		if n > 0 {
			seg := buf[:n]
			if prevCR && seg[0] == '\n' {
				seg = seg[1:]
			}
			prevCR = false
			if len(seg) > 0 {
				cnt, ok := scanPlain(seg)
				if !ok {
					return "", false
				}
				win = append(win, seg...)
				breaks += int64(cnt)
				prevCR = seg[len(seg)-1] == '\r'
			}
		}
		if rerr != nil {
			if rerr == io.EOF {
				break
			}
			return "", false
		}
	}
	eb := offsetAfterBreaksNL(win, int(want))
	ls := splitlinesPy(string(win[:eb]))
	if len(ls) == 0 {
		return "", true
	}
	if !full {
		for i := range ls {
			ls[i] = elideLine(ls[i])
		}
	}
	return strings.Join(ls, "\n") + "\n", true
}

func serveReadWindowFast(raw []byte, headV, tailV, linesV interface{}, full bool) (string, int, bool) {
	if sniffEnc(raw) != encUTF8 {
		return "", 0, false
	}
	lim := 8192
	if len(raw) < lim {
		lim = len(raw)
	}
	if hasNUL(raw[:lim]) {
		return "", 0, false
	}
	body := bytes.TrimPrefix(raw, bomBytes)
	if bytes.HasPrefix(raw, bomBytes) && !utf8.Valid(body) {
		return "", 0, false
	}
	if hasExoticBreaks(body) {
		return "", 0, false
	}
	total := totalLinesNL(body)
	var start1, end1 int64
	if pyTruthy(linesV) {
		s, e, ok := streamLinesWindow(linesV)
		if !ok {
			return "", 0, false
		}
		start1, end1 = s, e
	} else if headV != nil {
		h, herr := pyIntValue(headV)
		if herr != nil || h < 0 {
			return "", 0, false
		}
		start1, end1 = 1, h
	} else {
		return "", 0, false
	}
	sb := offsetAfterBreaksNL(body, int(start1-1))
	eb := sb
	if end1 >= start1 {
		eb = offsetAfterBreaksNLFrom(body, sb, int(end1-(start1-1)))
	}
	ls := splitlinesPy(string(body[sb:eb]))
	if len(ls) == 0 {
		return "", total, true
	}
	if !full {
		for i := range ls {
			ls[i] = elideLine(ls[i])
		}
	}
	return strings.Join(ls, "\n") + "\n", total, true
}

func sliceReadText(text string, headV, tailV, linesV interface{}, full bool) (string, *xerr) {
	ls := splitlinesPy(text)
	if pyTruthy(linesV) {
		start, end, lerr := linesRange(linesV, len(ls))
		if lerr != nil {
			return "", lerr
		}
		ls = pySlice(ls, start, end)
	} else if headV != nil {
		h, herr := pyIntValue(headV)
		if herr != nil {
			return "", herr
		}
		ls = pySlice(ls, 0, h)
	} else if tailV != nil {
		n, terr := pyIntValue(tailV)
		if terr != nil {
			return "", terr
		}
		if n > 0 {
			if n < int64(len(ls)) {
				ls = ls[int64(len(ls))-n:]
			}
		} else {
			ls = nil
		}
	}
	if len(ls) == 0 {
		return "", nil
	}
	if !full {
		for i := range ls {
			ls[i] = elideLine(ls[i])
		}
	}
	return strings.Join(ls, "\n") + "\n", nil
}

func grepCompileError(pattern string, err error) *xerr {
	inClass := false
	for i := 0; i < len(pattern); i++ {
		c := pattern[i]
		if c == '\\' && i+1 < len(pattern) {
			n := pattern[i+1]
			if !inClass && n >= '1' && n <= '9' {
				return &xerr{Class: "error", Msg: fmt.Sprintf("unsupported regexp construct: backreference \\%c", n)}
			}
			if !inClass && n == 'k' {
				return &xerr{Class: "error", Msg: "unsupported regexp construct: backreference \\k"}
			}
			i++
			continue
		}
		if c == '[' {
			inClass = true
		} else if c == ']' {
			inClass = false
		}
	}
	for _, tok := range []string{"(?=", "(?!", "(?<=", "(?<!", "(?>"} {
		if strings.Contains(pattern, tok) {
			return &xerr{Class: "error", Msg: fmt.Sprintf("unsupported regexp construct: %s", tok)}
		}
	}
	msg := strings.TrimPrefix(err.Error(), "error parsing regexp: ")
	return &xerr{Class: "error", Msg: msg}
}

// ---- Glob (v6) ----

// fnmatchSeg matches one path segment (or a whole string for grep --glob)
// against a fnmatch pattern. Both inputs must already be lowercased.
// Supports *, ?, and [...] classes with [!...] negation.
func fnmatchSeg(pattern, name string) bool {
	p := []rune(pattern)
	n := []rune(name)
	type key struct{ i, j int }
	memo := map[key]bool{}
	var rec func(i, j int) bool
	rec = func(i, j int) bool {
		k := key{i, j}
		if v, ok := memo[k]; ok {
			return v
		}
		res := false
		defer func() { memo[k] = res }()
		if i >= len(p) {
			res = j >= len(n)
			return res
		}
		c := p[i]
		switch c {
		case '*':
			for t := j; t <= len(n); t++ {
				if rec(i+1, t) {
					res = true
					return res
				}
			}
		case '?':
			if j < len(n) {
				res = rec(i+1, j+1)
			}
		case '[':
			// Find closing bracket.
			j2 := i + 1
			neg := false
			if j2 < len(p) && p[j2] == '!' {
				neg = true
				j2++
			}
			start := j2
			if start < len(p) && p[start] == ']' {
				j2++
			}
			for j2 < len(p) && p[j2] != ']' {
				j2++
			}
			if j2 >= len(p) || j >= len(n) {
				// Unterminated class: literal '['.
				if j < len(n) && n[j] == '[' {
					res = rec(i+1, j+1)
				}
				return res
			}
			matched := false
			ch := n[j]
			for t := start; t < j2; t++ {
				if t+2 < j2 && p[t+1] == '-' {
					if p[t] <= ch && ch <= p[t+2] {
						matched = true
					}
					t += 2
				} else if p[t] == ch {
					matched = true
				}
			}
			if matched != neg {
				res = rec(j2+1, j+1)
			}
		default:
			if j < len(n) && n[j] == c {
				res = rec(i+1, j+1)
			}
		}
		return res
	}
	return rec(0, 0)
}

// globMatchSegs matches pattern segments against target segments; a "**"
// segment spans any number of target segments including zero.
func globMatchSegs(psegs, tsegs []string) bool {
	type key struct{ i, j int }
	memo := map[key]bool{}
	var rec func(i, j int) bool
	rec = func(i, j int) bool {
		k := key{i, j}
		if v, ok := memo[k]; ok {
			return v
		}
		res := false
		defer func() { memo[k] = res }()
		switch {
		case i >= len(psegs):
			res = j >= len(tsegs)
		case psegs[i] == "**":
			for t := j; t <= len(tsegs); t++ {
				if rec(i+1, t) {
					res = true
					break
				}
			}
		case j >= len(tsegs):
			res = false
		case !fnmatchSeg(psegs[i], tsegs[j]):
			res = false
		default:
			res = rec(i+1, j+1)
		}
		return res
	}
	return rec(0, 0)
}

type walkPair struct{ full, rel string }

// walkFilesRel lists files under base as (full path, base-relative path with
// forward slashes). .git directories are always skipped.
func walkFilesRel(base string) []walkPair {
	if strings.ToLower(filepath.Base(filepath.Clean(base))) == ".git" {
		return nil
	}
	var out []walkPair
	_ = filepath.WalkDir(base, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			if d != nil && d.IsDir() {
				return fs.SkipDir
			}
			return nil
		}
		if d.IsDir() {
			if path != base && strings.ToLower(d.Name()) == ".git" {
				return fs.SkipDir
			}
			return nil
		}
		if d.Type()&fs.ModeSymlink != 0 {
			if st, serr := os.Stat(path); serr != nil || st.IsDir() {
				return nil
			}
		}
		rel, rerr := filepath.Rel(base, path)
		if rerr != nil {
			return nil
		}
		out = append(out, walkPair{full: path, rel: filepath.ToSlash(rel)})
		return nil
	})
	return out
}

func isASCIILetter(c byte) bool {
	return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')
}

// coreGlob mirrors the Python core_glob.
func coreGlob(patterns []string, root string) []string {
	results := map[string]bool{}
	for _, raw := range patterns {
		pat := strings.ReplaceAll(raw, "\\", "/")
		if pat == "" {
			continue
		}
		isAbs := strings.HasPrefix(pat, "/") || (len(pat) >= 2 && isASCIILetter(pat[0]) && pat[1] == ':')
		if isAbs {
			segs := strings.Split(pat, "/")
			gi := -1
			for idx, s := range segs {
				if strings.ContainsAny(s, "*?[") {
					gi = idx
					break
				}
			}
			var prefix, suffix []string
			if gi < 0 {
				prefix = segs[:len(segs)-1]
				suffix = segs[len(segs)-1:]
			} else {
				prefix = segs[:gi]
				suffix = segs[gi:]
			}
			var suf []string
			for _, s := range suffix {
				if s != "" {
					suf = append(suf, s)
				}
			}
			suffix = suf
			if len(suffix) == 0 {
				continue
			}
			var nonempty []string
			for _, s := range prefix {
				if s != "" {
					nonempty = append(nonempty, s)
				}
			}
			var base string
			switch {
			case strings.HasPrefix(pat, "//"):
				base = "//" + strings.Join(nonempty, "/")
			case strings.HasPrefix(pat, "/"):
				base = "/" + strings.Join(nonempty, "/")
			default:
				base = strings.Join(nonempty, "/")
				if strings.HasSuffix(base, ":") {
					base += "/"
				}
			}
			if base == "" {
				base = "/"
			}
			// Drive-letter bases like "S:/dir" need a trailing form WalkDir
			// accepts; filepath handles the slash form natively.
			slow := make([]string, len(suffix))
			for i, s := range suffix {
				slow[i] = strings.ToLower(s)
			}
			for _, wp := range walkFilesRel(base) {
				parts := strings.Split(wp.rel, "/")
				tsegs := make([]string, len(parts))
				for i, s := range parts {
					tsegs[i] = strings.ToLower(s)
				}
				if globMatchSegs(slow, tsegs) {
					results[filepath.ToSlash(wp.full)] = true
				}
			}
		} else {
			p := pat
			for strings.HasPrefix(p, "./") {
				p = p[2:]
			}
			var segs []string
			for _, s := range strings.Split(p, "/") {
				if s != "" && s != "." {
					segs = append(segs, s)
				}
			}
			if len(segs) == 0 {
				continue
			}
			ups := 0
			for len(segs) > 0 && segs[0] == ".." {
				ups++
				segs = segs[1:]
			}
			if len(segs) == 0 {
				continue
			}
			base := root
			if base == "" {
				base = "."
			}
			prefixOut := ""
			if ups > 0 {
				parts := []string{base}
				for i := 0; i < ups; i++ {
					parts = append(parts, "..")
				}
				base = filepath.Clean(filepath.Join(parts...))
				prefixOut = strings.Repeat("../", ups)
			}
			slow := make([]string, len(segs))
			for i, s := range segs {
				slow[i] = strings.ToLower(s)
			}
			for _, wp := range walkFilesRel(base) {
				parts := strings.Split(wp.rel, "/")
				tsegs := make([]string, len(parts))
				for i, s := range parts {
					tsegs[i] = strings.ToLower(s)
				}
				if globMatchSegs(slow, tsegs) {
					results[prefixOut+wp.rel] = true
				}
			}
		}
	}
	out := make([]string, 0, len(results))
	for r := range results {
		out = append(out, r)
	}
	sort.Strings(out)
	return out
}

// expandGrepPaths recurses into directory paths (files sorted, .git
// skipped). When globPat is non-empty, walked files are kept only when the
// file name or walked-root-relative path matches case-insensitively.
// Explicit file arguments pass through unchanged.
func expandGrepPaths(paths []string, globPat string) []string {
	var out []string
	gLower := ""
	if globPat != "" {
		gLower = strings.ToLower(globPat)
	}
	for _, pth := range paths {
		st, err := os.Stat(pth)
		if err == nil && st.IsDir() {
			if strings.ToLower(filepath.Base(filepath.Clean(pth))) == ".git" {
				continue
			}
			pairs := walkFilesRel(pth)
			sort.Slice(pairs, func(a, b int) bool { return pairs[a].rel < pairs[b].rel })
			for _, wp := range pairs {
				if gLower != "" {
					name := filepath.Base(wp.full)
					if !fnmatchSeg(gLower, strings.ToLower(name)) &&
						!fnmatchSeg(gLower, strings.ToLower(wp.rel)) {
						continue
					}
				}
				out = append(out, wp.full)
			}
		} else {
			out = append(out, pth)
		}
	}
	return out
}

func hasExoticBreaks(b []byte) bool {
	if bytes.IndexAny(b, "\v\f\x1c\x1d\x1e") >= 0 {
		return true
	}
	if bytes.Contains(b, []byte{0xC2, 0x85}) {
		return true
	}
	if bytes.Contains(b, []byte{0xE2, 0x80, 0xA8}) || bytes.Contains(b, []byte{0xE2, 0x80, 0xA9}) {
		return true
	}
	return false
}

func countBreaksNL(b []byte) int {
	return bytes.Count(b, []byte{'\n'}) + bytes.Count(b, []byte{'\r'}) - bytes.Count(b, []byte{'\r', '\n'})
}

func lineSpanNL(b []byte, start int) (int, int) {
	n1 := bytes.IndexByte(b[start:], '\n')
	limit := len(b)
	if n1 >= 0 {
		limit = start + n1
	}
	r1 := bytes.IndexByte(b[start:limit], '\r')
	term := -1
	termByte := byte(0)
	switch {
	case n1 >= 0 && r1 >= 0:
		if r1 < n1 {
			term, termByte = r1, '\r'
		} else {
			term, termByte = n1, '\n'
		}
	case n1 >= 0:
		term, termByte = n1, '\n'
	case r1 >= 0:
		term, termByte = r1, '\r'
	}
	if term < 0 {
		return len(b), len(b)
	}
	ce := start + term
	ns := ce + 1
	if termByte == '\r' && ns < len(b) && b[ns] == '\n' {
		ns++
	}
	return ce, ns
}

func offsetAfterBreaksNL(b []byte, count int) int {
	return offsetAfterBreaksNLFrom(b, 0, count)
}

func offsetAfterBreaksNLFrom(b []byte, from int, count int) int {
	pos := from
	remaining := count
	var prevLast byte
	hasPrev := false
	for remaining > 0 && pos < len(b) {
		blockEnd := pos + 1<<20
		if blockEnd > len(b) {
			blockEnd = len(b)
		}
		bc := countBreaksNL(b[pos:blockEnd])
		if hasPrev && prevLast == '\r' && b[pos] == '\n' {
			bc--
		}
		if bc < remaining {
			remaining -= bc
			prevLast = b[blockEnd-1]
			hasPrev = true
			pos = blockEnd
			continue
		}
		for remaining > 0 && pos < len(b) {
			_, ns := lineSpanNL(b, pos)
			if ns <= pos {
				return pos
			}
			pos = ns
			remaining--
		}
		return pos
	}
	return pos
}

func totalLinesNL(b []byte) int {
	if len(b) == 0 {
		return 0
	}
	n := countBreaksNL(b)
	last := b[len(b)-1]
	if last != '\n' && last != '\r' {
		n++
	}
	return n
}

type nlCursor struct {
	body      []byte
	countedTo int
	breaks    int
	lineStart int
}

func (c *nlCursor) advance(hit int) (int, int, int, int) {
	c.breaks += countBreaksNL(c.body[c.countedTo:hit])
	c.countedTo = hit
	lineNo := c.breaks + 1
	ls := c.lineStart
	end := hit
	for {
		lo := end - 65536
		if lo < ls {
			lo = ls
		}
		seg := c.body[lo:end]
		cand := -1
		if i := bytes.LastIndexByte(seg, '\n'); i >= 0 {
			cand = lo + i + 1
		}
		if i := bytes.LastIndexByte(seg, '\r'); i >= 0 && lo+i+1 > cand {
			cand = lo + i + 1
		}
		if cand >= 0 {
			ls = cand
			break
		}
		if lo <= ls {
			break
		}
		end = lo
	}
	c.lineStart = ls
	ce, ns := lineSpanNL(c.body, ls)
	return lineNo, ls, ce, ns
}

func fastGrepLiteral(body []byte, pattern, path string, maxMatches int64, full bool, outLines *[]string, capped *bool) {
	needle := []byte(pattern)
	cur := &nlCursor{body: body}
	pos := 0
	for pos < len(body) {
		idx := bytes.Index(body[pos:], needle)
		if idx < 0 {
			break
		}
		hit := pos + idx
		lineNo, ls, ce, ns := cur.advance(hit)
		if maxMatches > 0 && int64(len(*outLines)) >= maxMatches {
			*capped = true
			return
		}
		content := string(body[ls:ce])
		if !full {
			content = elideLine(content)
		}
		*outLines = append(*outLines, fmt.Sprintf("%s:%d:%s", path, lineNo, content))
		pos = ns
	}
}

func fastGrepRegexPrefix(body, prefix []byte, rx *regexp.Regexp, path string, maxMatches int64, full bool, outLines *[]string, capped *bool) {
	cur := &nlCursor{body: body}
	pos := 0
	for pos < len(body) {
		idx := bytes.Index(body[pos:], prefix)
		if idx < 0 {
			break
		}
		hit := pos + idx
		lineNo, ls, ce, ns := cur.advance(hit)
		if rx.Match(body[ls:ce]) {
			if maxMatches > 0 && int64(len(*outLines)) >= maxMatches {
				*capped = true
				return
			}
			content := string(body[ls:ce])
			if !full {
				content = elideLine(content)
			}
			*outLines = append(*outLines, fmt.Sprintf("%s:%d:%s", path, lineNo, content))
		}
		pos = ns
	}
}

func coreGrep(pattern string, files []string, ignoreCase bool, maxMatches int64, full bool, globPat string) (string, int, []string, bool, *xerr) {
	pat := pattern
	if ignoreCase {
		pat = "(?i)" + pat
	}
	literal := !ignoreCase && !strings.ContainsAny(pattern, "\\.+*?()|[]{}^$")
	var rx *regexp.Regexp
	if !literal {
		var err error
		rx, err = compileRegexCached(pat)
		if err != nil {
			return "", 0, nil, false, grepCompileError(pattern, err)
		}
	}
	files = expandGrepPaths(files, globPat)
	var outLines []string
	var skipped []string
	capped := false
	for _, path := range files {
		raw, rerr := os.ReadFile(path)
		if rerr != nil {
			continue
		}
		enc := sniffEnc(raw)
		if !capped && enc == encUTF8 {
			body := bytes.TrimPrefix(raw, bomBytes)
			lim := 8192
			if len(raw) < lim {
				lim = len(raw)
			}
			validOK := !bytes.HasPrefix(raw, bomBytes)
			if !validOK {
				validOK = utf8.Valid(body)
			}
			if validOK && !hasNUL(raw[:lim]) && !hasExoticBreaks(body) {
				if literal && !strings.ContainsAny(pattern, "\n\r") {
					fastGrepLiteral(body, pattern, path, maxMatches, full, &outLines, &capped)
					continue
				}
				if !literal && !ignoreCase {
					if prefix, _ := rx.LiteralPrefix(); len(prefix) > 0 && !strings.ContainsAny(prefix, "\n\r") {
						fastGrepRegexPrefix(body, []byte(prefix), rx, path, maxMatches, full, &outLines, &capped)
						continue
					}
				}
			}
		}
		text, ok := tryDecodeRaw(raw, enc)
		if !ok {
			skipped = append(skipped, path)
			continue
		}
		if enc == encUTF16LE || enc == encUTF16BE {
			if strings.ContainsRune(text, '\x00') {
				skipped = append(skipped, path)
				continue
			}
		} else {
			lim := 8192
			if len(raw) < lim {
				lim = len(raw)
			}
			if hasNUL(raw[:lim]) {
				skipped = append(skipped, path)
				continue
			}
		}
		ls := splitlinesPy(text)
		for i, line := range ls {
			if literal {
				if !strings.Contains(line, pattern) {
					continue
				}
			} else if !rx.MatchString(line) {
				continue
			}
			if maxMatches > 0 && int64(len(outLines)) >= maxMatches {
				capped = true
				continue
			}
			content := line
			if !full {
				content = elideLine(line)
			}
			outLines = append(outLines, fmt.Sprintf("%s:%d:%s", path, i+1, content))
		}
	}
	return strings.Join(outLines, "\n"), len(outLines), skipped, capped, nil
}

func coreHash(files []string) (string, *xerr) {
	lines := make([]string, 0, len(files))
	for _, path := range files {
		raw, err := os.ReadFile(path)
		if err != nil {
			return "", osify(path, err)
		}
		lines = append(lines, sha256Hex(raw)+"  "+path)
	}
	return strings.Join(lines, "\n"), nil
}

func coreCheck(files []string) (string, int) {
	var lines []string
	bad := 0
	for _, path := range files {
		raw, err := os.ReadFile(path)
		if err != nil {
			lines = append(lines, fmt.Sprintf("%s: ERROR %s", path, osify(path, err).Msg))
			bad++
			continue
		}
		enc := sniffEnc(raw)
		bom := hasAnyBOM(raw)
		text, decOK := tryDecodeRaw(raw, enc)
		nl := "LF"
		if decOK {
			if strings.Contains(text, "\r\n") {
				nl = "CRLF"
			}
		} else if bytes.Contains(raw, []byte("\r\n")) {
			nl = "CRLF"
		}
		js := "-"
		if enc == encLatin1 {
			js = "-"
		} else if isJSONPath(path) && decOK {
			_, jerr := parseJSONDoc(text)
			if jerr == nil {
				js = "ok"
			} else {
				js = fmt.Sprintf("INVALID (%s line %d col %d)", jerr.JSONMsg, jerr.JSONLine, jerr.JSONCol)
				bad++
			}
		}
		if bom {
			bad++
		}
		lines = append(lines, fmt.Sprintf("%s: bytes=%d bom=%s nl=%s json=%s sha256=%s",
			path, len(raw), boolLower(bom), nl, js, sha256Hex(raw)[:12]))
	}
	return strings.Join(lines, "\n"), bad
}

// ---- Core run ----

func pyReprList(items []string) string {
	parts := make([]string, len(items))
	for i, s := range items {
		parts[i] = pyReprStr(s)
	}
	return "[" + strings.Join(parts, ", ") + "]"
}

func coreRun(op *JObj) (string, *xerr) {
	timeoutSec := 120.0
	timeoutStr := "120"
	if tv, has := op.Get("timeout"); has {
		f, ferr := pyFloatValue(tv)
		if ferr != nil {
			return "", ferr
		}
		timeoutSec = f
		timeoutStr = pyStr(tv)
	}
	var cmdList []string
	argvV, hasArgv := op.Get("argv")
	if hasArgv {
		switch t := argvV.(type) {
		case JArr:
			for _, el := range t {
				if s, ok := el.(string); ok {
					cmdList = append(cmdList, s)
				} else {
					cmdList = append(cmdList, pyStr(el))
				}
			}
		case string:
			cmdList = []string{t}
		default:
			return "", typeErr("argv must be a list of strings")
		}
		if len(cmdList) == 0 {
			return "", &xerr{Class: "IndexError", Msg: "list index out of range"}
		}
	} else {
		cv, hasCmd := op.Get("cmd")
		if !hasCmd {
			return "", keyErr("cmd")
		}
		cs, ok := cv.(string)
		if !ok {
			return "", typeErr("cmd must be a string")
		}
		if runtime.GOOS == "windows" {
			cmdList = []string{"powershell", "-NoProfile", "-Command", cs}
		} else {
			cmdList = []string{"sh", "-c", cs}
		}
	}
	dir := ""
	if cv, has := op.Get("cwd"); has && cv != nil {
		s, ok := cv.(string)
		if !ok {
			return "", typeErr("cwd must be a string")
		}
		dir = s
		if _, serr := os.Stat(dir); serr != nil {
			return "", osify(dir, serr)
		}
	}
	var stdinReader io.Reader
	if iv, has := op.Get("input"); has && iv != nil {
		s, ok := iv.(string)
		if !ok {
			return "", typeErr("input must be a string")
		}
		stdinReader = strings.NewReader(s)
	}
	var ctx context.Context
	var cancel context.CancelFunc
	if timeoutSec > 0 && timeoutSec*1e9 < 9.0e18 {
		ctx, cancel = context.WithTimeout(context.Background(), time.Duration(timeoutSec*float64(time.Second)))
		defer cancel()
	} else if timeoutSec <= 0 {
		ctx, cancel = context.WithTimeout(context.Background(), 0)
		defer cancel()
	} else {
		ctx = context.Background()
	}
	var cmd *exec.Cmd
	if runtime.GOOS != "windows" && !hasArgv {
		cmd = exec.CommandContext(ctx, "sh", "-c", cmdList[2])
	} else {
		cmd = exec.CommandContext(ctx, cmdList[0], cmdList[1:]...)
	}
	cmd.Dir = dir
	cmd.Stdin = stdinReader
	var outBuf, errBuf bytes.Buffer
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf
	runErr := cmd.Run()
	timedOut := ctx.Err() == context.DeadlineExceeded
	stdout := strings.ToValidUTF8(outBuf.String(), "\uFFFD")
	stderr := strings.ToValidUTF8(errBuf.String(), "\uFFFD")
	out := stdout
	if stderr != "" {
		if out != "" {
			out += "[stderr]\n" + stderr
		} else {
			out = stderr
		}
	}
	if ur := []rune(out); len(ur) > 8000 {
		out = string(ur[:8000]) + "\n...[truncated]"
	}
	if timedOut && runErr != nil {
		return "", &xerr{Class: "TimeoutExpired",
			Msg: fmt.Sprintf("Command '%s' timed out after %s seconds", pyReprList(cmdList), timeoutStr)}
	}
	if runErr != nil {
		var ee *exec.ExitError
		if errors.As(runErr, &ee) {
			return "", opErr(fmt.Sprintf("exit %d: %s", ee.ExitCode(), strings.TrimSpace(out)))
		}
		if errors.Is(runErr, exec.ErrNotFound) || errors.Is(runErr, fs.ErrNotExist) {
			return "", fileNotFoundErr(cmdList[0])
		}
		return "", &xerr{Class: "OSError", Msg: runErr.Error()}
	}
	if strings.TrimSpace(out) == "" {
		return "exit 0 (no output)", nil
	}
	return out, nil
}

// ---- Field helpers for ops ----

func reqString(v interface{}, field string) (string, *xerr) {
	s, ok := v.(string)
	if !ok {
		return "", typeErr(fmt.Sprintf("%s must be a string", field))
	}
	return s, nil
}

func reqFileField(op *JObj) (string, *xerr) {
	if v, has := op.Get("file"); has {
		return reqString(v, "file")
	}
	if v, has := op.Get("path"); has {
		return reqString(v, "path")
	}
	return "", keyErr("file")
}

func fileFieldOf(op *JObj) (interface{}, bool) {
	if v, has := op.Get("file"); has {
		return v, true
	}
	return op.Get("path")
}

func reqFilesField(op *JObj) ([]string, *xerr) {
	if v, has := op.Get("files"); has {
		switch t := v.(type) {
		case JArr:
			out := make([]string, 0, len(t))
			for _, el := range t {
				if s, ok := el.(string); ok {
					out = append(out, s)
				} else {
					out = append(out, pyStr(el))
				}
			}
			return out, nil
		case string:
			return []string{t}, nil
		default:
			return nil, typeErr("files must be a list of strings")
		}
	}
	if v, has := fileFieldOf(op); has {
		s, err := reqString(v, "file")
		if err != nil {
			return nil, err
		}
		return []string{s}, nil
	}
	return nil, keyErr("files")
}

func resolveFrag(op *JObj) (string, *xerr) {
	if tv, has := op.Get("text"); has && tv != nil {
		return reqString(tv, "text")
	}
	for _, k := range []string{"from", "from_file"} {
		if fv, has := op.Get(k); has && pyTruthy(fv) {
			fs, err := reqString(fv, k)
			if err != nil {
				return "", err
			}
			return fragText(fs)
		}
	}
	return "", keyErr("from")
}

func optExpectHash(op *JObj) interface{} {
	if v, has := op.Get("expect_hash"); has {
		return v
	}
	if v, has := op.Get("hash"); has {
		return v
	}
	return nil
}

// ---- Cross-process per-file locks (OS-released, byte locks in %TEMP%\forgers-locks) ----

var (
	procLockFileEx   = kernel32DLL.NewProc("LockFileEx")
	procUnlockFileEx = kernel32DLL.NewProc("UnlockFileEx")
)

const lockfileExclusiveLock = 0x00000002

// lockOffset maps an absolute target path to a byte offset in the shared lock
// file via sha256. Distinct paths colliding on an offset only share a mutex.
func lockOffset(target string) (uint64, *xerr) {
	abs, err := filepath.Abs(target)
	if err != nil {
		return 0, osify(target, err)
	}
	abs = filepath.Clean(abs)
	if runtime.GOOS == "windows" {
		abs = strings.ToLower(abs)
	}
	sum := sha256.Sum256([]byte(abs))
	return binary.LittleEndian.Uint64(sum[:8]) & 0x7fffffffffffffff, nil
}

func lockFilePath() (string, *xerr) {
	dir := os.Getenv("TEMP")
	if dir == "" {
		dir = os.TempDir()
	}
	ldir := filepath.Join(dir, "forgers-locks")
	if err := os.MkdirAll(ldir, 0777); err != nil {
		return "", osify(ldir, err)
	}
	return filepath.Join(ldir, "forgers.lock"), nil
}

func lockCall(f *os.File, off uint64, unlock bool) (uintptr, error) {
	var ol syscall.Overlapped
	ol.Offset = uint32(off & 0xffffffff)
	ol.OffsetHigh = uint32(off >> 32)
	if unlock {
		r1, _, e1 := procUnlockFileEx.Call(uintptr(f.Fd()), 0, 1, 0, uintptr(unsafe.Pointer(&ol)))
		return r1, e1
	}
	r1, _, e1 := procLockFileEx.Call(uintptr(f.Fd()), lockfileExclusiveLock, 0, 1, 0, uintptr(unsafe.Pointer(&ol)))
	return r1, e1
}

// lockPaths takes exclusive OS byte locks in one sidecar for every distinct
// target, in sorted byte-offset order to avoid deadlocks. The OS releases the
// locks if the process dies; the returned func unlocks and closes the handle.
func lockPaths(targets []string) (func(), *xerr) {
	seen := map[uint64]bool{}
	var offs []uint64
	for _, t := range targets {
		if t == "" {
			continue
		}
		off, lerr := lockOffset(t)
		if lerr != nil {
			return nil, lerr
		}
		if !seen[off] {
			seen[off] = true
			offs = append(offs, off)
		}
	}
	if len(offs) == 0 {
		return func() {}, nil
	}
	sort.Slice(offs, func(i, j int) bool { return offs[i] < offs[j] })
	lp, lerr := lockFilePath()
	if lerr != nil {
		return nil, lerr
	}
	f, err := os.OpenFile(lp, os.O_CREATE|os.O_RDWR, 0666)
	if err != nil {
		return nil, osify(lp, err)
	}
	held := make([]uint64, 0, len(offs))
	release := func() {
		for i := len(held) - 1; i >= 0; i-- {
			lockCall(f, held[i], true)
		}
		f.Close()
	}
	for _, off := range offs {
		r1, e1 := lockCall(f, off, false)
		if r1 == 0 {
			release()
			if e1 != nil && e1 != syscall.Errno(0) {
				return nil, opErr(fmt.Sprintf("lock failed for %s: %v", lp, e1))
			}
			return nil, opErr(fmt.Sprintf("lock failed for %s", lp))
		}
		held = append(held, off)
	}
	return release, nil
}

func doDeletePath(path string, backup bool) *xerr {
	lst, err := os.Lstat(path)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return fileNotFoundErr(path)
		}
		return osify(path, err)
	}
	if lst.IsDir() {
		return opErr(fmt.Sprintf("%s: is a directory", path))
	}
	if backup {
		bak := path + ".pre-edit.bak"
		if _, err := os.Lstat(bak); err == nil {
			if err := os.Remove(bak); err != nil {
				return osify(bak, err)
			}
		}
		if err := os.Rename(path, bak); err != nil {
			return osify(path, err)
		}
		return nil
	}
	if err := os.Remove(path); err != nil {
		return osify(path, err)
	}
	return nil
}

func moveFallback(from, to string) *xerr {
	lst, err := os.Lstat(from)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return fileNotFoundErr(from)
		}
		return osify(from, err)
	}
	if lst.Mode()&os.ModeSymlink != 0 {
		target, rerr := os.Readlink(from)
		if rerr != nil {
			return osify(from, rerr)
		}
		if serr := os.Symlink(target, to); serr != nil {
			return osify(to, serr)
		}
		if rerr := os.Remove(from); rerr != nil {
			return osify(from, rerr)
		}
		return nil
	}
	raw, rerr := os.ReadFile(from)
	if rerr != nil {
		return osify(from, rerr)
	}
	perm := lst.Mode().Perm()
	if perm == 0 {
		perm = 0666
	}
	if werr := os.WriteFile(to, raw, perm); werr != nil {
		return osify(to, werr)
	}
	if rerr := os.Remove(from); rerr != nil {
		return osify(from, rerr)
	}
	return nil
}

func doRenamePath(from, to string) *xerr {
	if _, err := os.Lstat(from); err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return fileNotFoundErr(from)
		}
		return osify(from, err)
	}
	if _, err := os.Lstat(to); err == nil {
		return opErr(fmt.Sprintf("%s: destination exists: %s", from, to))
	} else if !errors.Is(err, fs.ErrNotExist) {
		return osify(to, err)
	}
	if err := os.MkdirAll(filepath.Dir(to), 0777); err != nil {
		return osify(to, err)
	}
	if err := os.Rename(from, to); err == nil {
		return nil
	}
	return moveFallback(from, to)
}

func coreDeleteOp(path string, backup bool, expect interface{}) (string, *xerr) {
	lst, err := os.Lstat(path)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return "", fileNotFoundErr(path)
		}
		return "", osify(path, err)
	}
	if lst.IsDir() {
		return "", opErr(fmt.Sprintf("%s: is a directory", path))
	}
	if pyTruthy(expect) {
		raw, rerr := os.ReadFile(path)
		if rerr != nil {
			return "", osify(path, rerr)
		}
		if gerr := guardCore(path, []string{sha256Hex(raw)}, expect); gerr != nil {
			return "", gerr
		}
	}
	if werr := doDeletePath(path, backup); werr != nil {
		return "", werr
	}
	return fmt.Sprintf("deleted %s", path), nil
}

func coreRenameOp(op *JObj, from string, expect interface{}) (string, *xerr) {
	toV, hasTo := op.Get("to")
	if !hasTo {
		toV, hasTo = op.Get("dest")
	}
	if !hasTo {
		toV, hasTo = op.Get("target")
	}
	if !hasTo {
		return "", keyErr("to")
	}
	to, terr := reqString(toV, "to")
	if terr != nil {
		return "", terr
	}
	if _, err := os.Lstat(from); err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return "", fileNotFoundErr(from)
		}
		return "", osify(from, err)
	}
	if pyTruthy(expect) {
		raw, rerr := os.ReadFile(from)
		if rerr != nil {
			return "", osify(from, rerr)
		}
		if gerr := guardCore(from, []string{sha256Hex(raw)}, expect); gerr != nil {
			return "", gerr
		}
	}
	if werr := doRenamePath(from, to); werr != nil {
		return "", werr
	}
	return fmt.Sprintf("renamed %s to %s", from, to), nil
}

// ---- Core file ops (serve/exec; mirror incumbent core_file_op) ----

func renameDestOf(op *JObj) string {
	for _, fld := range []string{"to", "dest", "target"} {
		if tv, has := op.Get(fld); has {
			if ts, ok := tv.(string); ok {
				return ts
			}
			return ""
		}
	}
	return ""
}

func coreFileOp(op *JObj) (string, *xerr) {
	kindV, _ := op.Get("op")
	kind, _ := kindV.(string)
	path, perr := reqFileField(op)
	if perr != nil {
		return "", perr
	}
	targets := []string{path}
	if kind == "rename" {
		if to := renameDestOf(op); to != "" {
			targets = append(targets, to)
		}
	}
	rel, lerr := lockPaths(targets)
	if lerr != nil {
		return "", lerr
	}
	defer rel()
	return coreFileOpInner(op)
}

func coreFileOpInner(op *JObj) (string, *xerr) {
	kindV, _ := op.Get("op")
	kind, _ := kindV.(string)
	path, perr := reqFileField(op)
	if perr != nil {
		return "", perr
	}
	syncv := true
	if v, has := op.Get("sync"); has {
		syncv = pyTruthy(v)
	}
	backupv := true
	if v, has := op.Get("backup"); has {
		backupv = pyTruthy(v)
	}
	expect := optExpectHash(op)
	if kind == "delete" {
		return coreDeleteOp(path, backupv, expect)
	}
	if kind == "rename" {
		return coreRenameOp(op, path, expect)
	}
	switch kind {
	case "write":
		text, ferr := resolveFrag(op)
		if ferr != nil {
			return "", ferr
		}
		enc := encUTF8
		var origRaw []byte
		if _, serr := os.Stat(path); serr == nil {
			origText, raw, fenc, rerr := readTextEnc(path)
			if rerr != nil {
				return "", rerr
			}
			enc = fenc
			origRaw = raw
			if gerr := guardCoreE(path, raw, origText, enc, expect); gerr != nil {
				return "", gerr
			}
		}
		if jerr := checkJSON(path, text); jerr != nil {
			return "", jerr
		}
		if werr := writeAtomicEnc(path, text, backupv, syncv, enc, origRaw); werr != nil {
			return "", werr
		}
		return fmt.Sprintf("written %s (%d bytes)", path, len(text)), nil
	}
	text, raw, enc, rerr := readTextEnc(path)
	if rerr != nil {
		return "", rerr
	}
	if gerr := guardCoreE(path, raw, text, enc, expect); gerr != nil {
		return "", gerr
	}
	nl := dominantNL(text)
	switch kind {
	case "append":
		frag, ferr := resolveFrag(op)
		if ferr != nil {
			return "", ferr
		}
		newText := text + toNL(frag, nl)
		if jerr := checkJSON(path, newText); jerr != nil {
			return "", jerr
		}
		if werr := writeAtomicEnc(path, newText, backupv, syncv, enc, raw); werr != nil {
			return "", werr
		}
		return fmt.Sprintf("appended %s", path), nil
	case "replace":
		oldV, hasOld := op.Get("old")
		if !hasOld {
			return "", keyErr("old")
		}
		newV, hasNew := op.Get("new")
		if !hasNew {
			return "", keyErr("new")
		}
		oldS, e1 := reqString(oldV, "old")
		if e1 != nil {
			return "", e1
		}
		newS, e2 := reqString(newV, "new")
		if e2 != nil {
			return "", e2
		}
		countV, hasCount := op.Get("count")
		if !hasCount {
			countV = "1"
		}
		sk, sn, cerr := parseCountVal(countV)
		if cerr != nil {
			return "", opErr(fmt.Sprintf("%s: count guard failed (%s)", path, cerr.Msg))
		}
		newText, found, aerr := applyReplace(text, oldS, newS, sk, sn, nl)
		if aerr != nil {
			return "", opErr(fmt.Sprintf("%s: count guard failed (%s)", path, aerr.Msg))
		}
		if jerr := checkJSON(path, newText); jerr != nil {
			return "", jerr
		}
		if werr := writeAtomicEnc(path, newText, backupv, syncv, enc, raw); werr != nil {
			return "", werr
		}
		return fmt.Sprintf("%d replacement(s) in %s", found, path), nil
	case "regex":
		patV, hasPat := op.Get("pattern")
		if !hasPat {
			patV, hasPat = op.Get("old")
		}
		if !hasPat {
			return "", keyErr("pattern")
		}
		newV, hasNew := op.Get("new")
		if !hasNew {
			newV, hasNew = op.Get("repl")
		}
		if !hasNew {
			newV, hasNew = op.Get("replacement")
		}
		if !hasNew {
			return "", keyErr("new")
		}
		patS, e1 := reqString(patV, "pattern")
		if e1 != nil {
			return "", e1
		}
		newS, e2 := reqString(newV, "new")
		if e2 != nil {
			return "", e2
		}
		countV, hasCount := op.Get("count")
		if !hasCount {
			countV = "1"
		}
		sk, sn, cerr := parseCountVal(countV)
		if cerr != nil {
			return "", opErr(fmt.Sprintf("%s: count guard failed (%s)", path, cerr.Msg))
		}
		newText, found, aerr := applyRegex(text, patS, newS, sk, sn, nl)
		if aerr != nil {
			return "", opErr(fmt.Sprintf("%s: %s", path, aerr.Msg))
		}
		if jerr := checkJSON(path, newText); jerr != nil {
			return "", jerr
		}
		dryRun := false
		if dv, has := op.Get("dry_run"); has {
			dryRun = pyTruthy(dv)
		}
		if dv, has := op.Get("dry-run"); has {
			dryRun = dryRun || pyTruthy(dv)
		}
		if dryRun {
			return unifiedDiff(text, newText, path, false, nl), nil
		}
		if werr := writeAtomicEnc(path, newText, backupv, syncv, enc, raw); werr != nil {
			return "", werr
		}
		return fmt.Sprintf("%d replacement(s) in %s", found, path), nil
	case "json-set":
		keyV, hasKey := op.Get("key")
		if !hasKey {
			return "", keyErr("key")
		}
		valV, _ := op.Get("value")
		typeV, hasType := op.Get("type")
		if !hasType {
			typeV = "auto"
		}
		newText, aerr := applyJSONSet(text, keyV, valV, typeV)
		if aerr != nil {
			return "", opErr(fmt.Sprintf("%s: %s", path, aerr.Msg))
		}
		if jerr := checkJSON(path, newText); jerr != nil {
			return "", jerr
		}
		if werr := writeAtomicEnc(path, newText, backupv, syncv, enc, raw); werr != nil {
			return "", werr
		}
		return fmt.Sprintf("set %s in %s", pyStr(keyV), path), nil
	case "toml-set":
		keyV, hasKey := op.Get("key")
		if !hasKey {
			return "", keyErr("key")
		}
		valV, _ := op.Get("value")
		typeV, hasType := op.Get("type")
		if !hasType {
			typeV = "auto"
		}
		newText, aerr := applyTOMLSet(text, keyV, valV, typeV)
		if aerr != nil {
			return "", opErr(fmt.Sprintf("%s: %s", path, aerr.Msg))
		}
		if jerr := checkJSON(path, newText); jerr != nil {
			return "", jerr
		}
		if werr := writeAtomicEnc(path, newText, backupv, syncv, enc, raw); werr != nil {
			return "", werr
		}
		return fmt.Sprintf("set %s in %s", pyStr(keyV), path), nil
	case "env-set":
		keyV, hasKey := op.Get("key")
		if !hasKey {
			return "", keyErr("key")
		}
		valV, _ := op.Get("value")
		typeV, hasType := op.Get("type")
		if !hasType {
			typeV = "auto"
		}
		newText, aerr := applyEnvSet(text, keyV, valV, typeV)
		if aerr != nil {
			return "", opErr(fmt.Sprintf("%s: %s", path, aerr.Msg))
		}
		if jerr := checkJSON(path, newText); jerr != nil {
			return "", jerr
		}
		if werr := writeAtomicEnc(path, newText, backupv, syncv, enc, raw); werr != nil {
			return "", werr
		}
		return fmt.Sprintf("set %s in %s", pyStr(keyV), path), nil
	}
	return "", opErr(fmt.Sprintf("unknown file op %s", pyReprStr(kind)))
}

// ---- execute_op (serve/exec dispatch) ----

type readStubEntry struct {
	sha     string
	lines   int
	mtimeNs int64
	size    int64
}

type readStubCache struct {
	mu      sync.Mutex
	entries map[string]readStubEntry
	order   []string
}

func newReadStubCache() *readStubCache {
	return &readStubCache{entries: map[string]readStubEntry{}}
}

func (c *readStubCache) get(key string) (readStubEntry, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	e, ok := c.entries[key]
	return e, ok
}

func (c *readStubCache) put(key string, e readStubEntry) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if _, exists := c.entries[key]; exists {
		for i, k := range c.order {
			if k == key {
				c.order = append(c.order[:i], c.order[i+1:]...)
				break
			}
		}
	}
	c.entries[key] = e
	c.order = append(c.order, key)
	for len(c.order) > 64 {
		old := c.order[0]
		c.order = c.order[1:]
		delete(c.entries, old)
	}
}

func (c *readStubCache) invalidateFile(file string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	prefix := file + "\x00"
	keep := c.order[:0]
	for _, k := range c.order {
		if strings.HasPrefix(k, prefix) {
			delete(c.entries, k)
		} else {
			keep = append(keep, k)
		}
	}
	c.order = keep
}

func stubKeyPart(v interface{}, present bool) string {
	if !present {
		return "\x00absent"
	}
	return encCompact(v)
}

func executeOp(opV interface{}) (string, *xerr) {
	return executeOpCached(opV, nil)
}

func executeOpCached(opV interface{}, stub *readStubCache) (string, *xerr) {
	obj, ok := opV.(*JObj)
	if !ok {
		return "", &xerr{Class: "AttributeError",
			Msg: fmt.Sprintf("'%s' object has no attribute 'get'", pyTypeName(opV))}
	}
	kindV, hasKind := obj.Get("op")
	kind, isStr := kindV.(string)
	if !isStr {
		rv := kindV
		if !hasKind {
			rv = nil
		}
		return "", opErr(fmt.Sprintf("unknown op %s", pyReprVal(rv)))
	}
	switch kind {
	case "ping":
		return "pong", nil
	case "echo":
		tv, has := obj.Get("text")
		if !has {
			return "", nil
		}
		return pyStr(tv), nil
	case "glob":
		var pats []string
		if pv, has := obj.Get("patterns"); has {
			switch t := pv.(type) {
			case JArr:
				for _, el := range t {
					if s, ok := el.(string); ok {
						pats = append(pats, s)
					} else {
						pats = append(pats, pyStr(el))
					}
				}
			case string:
				pats = []string{t}
			case nil:
			default:
				pats = []string{pyStr(pv)}
			}
		} else if pv, has := obj.Get("pattern"); has {
			switch t := pv.(type) {
			case JArr:
				for _, el := range t {
					if s, ok := el.(string); ok {
						pats = append(pats, s)
					} else {
						pats = append(pats, pyStr(el))
					}
				}
			case string:
				pats = []string{t}
			case nil:
			default:
				pats = []string{pyStr(pv)}
			}
		}
		root := "."
		if rv, has := obj.Get("root"); has && rv != nil {
			if rs, ok := rv.(string); ok && rs != "" {
				root = rs
			} else if !ok {
				root = pyStr(rv)
			}
		}
		return strings.Join(coreGlob(pats, root), "\n"), nil
	case "replace", "json-set", "write", "append", "toml-set", "env-set", "delete", "rename", "regex":
		out, ferr := coreFileOp(obj)
		if ferr == nil && stub != nil {
			if p, perr := reqFileField(obj); perr == nil {
				stub.invalidateFile(p)
				if kind == "rename" {
					for _, destField := range []string{"to", "dest", "target"} {
						if tv, has := obj.Get(destField); has {
							if ts, tok := tv.(string); tok {
								stub.invalidateFile(ts)
							}
							break
						}
					}
				}
			}
		}
		return out, ferr
	case "read":
		file, ferr := reqFileField(obj)
		if ferr != nil {
			return "", ferr
		}
		headV, hasHead := obj.Get("head")
		tailV, hasTail := obj.Get("tail")
		linesV, hasLines := obj.Get("lines")
		full := false
		if fv, has := obj.Get("full"); has {
			full = pyTruthy(fv)
		}
		if stub == nil {
			return coreRead(file, headV, tailV, linesV, full)
		}
		key := file + "\x00" + stubKeyPart(headV, hasHead) + "\x00" + stubKeyPart(tailV, hasTail) + "\x00" + stubKeyPart(linesV, hasLines) + "\x00" + stubKeyPart(full, true)
		var mtimeNs, sizeStat int64
		if fi, serr := os.Stat(file); serr == nil {
			mtimeNs, sizeStat = fi.ModTime().UnixNano(), fi.Size()
			if !full {
				if e, ok := stub.get(key); ok && e.sha != "" && e.mtimeNs == mtimeNs && e.size == sizeStat {
					return fmt.Sprintf("UNCHANGED sha256:%s bytes:%d lines:%d", e.sha[:12], e.size, e.lines), nil
				}
			}
		}
		raw, rerr := os.ReadFile(file)
		if rerr != nil {
			return "", osify(file, rerr)
		}
		sha := ""
		if !full {
			sha = sha256Hex(raw)
			if e, ok := stub.get(key); ok && e.sha == sha {
				return fmt.Sprintf("UNCHANGED sha256:%s bytes:%d lines:%d", sha[:12], len(raw), e.lines), nil
			}
		}
		if out, total, ok := serveReadWindowFast(raw, headV, tailV, linesV, full); ok {
			stub.put(key, readStubEntry{sha: sha, lines: total, mtimeNs: mtimeNs, size: sizeStat})
			return out, nil
		}
		text, _, derr := decodeStrict(file, raw)
		if derr != nil {
			return "", derr
		}
		out, serr := sliceReadText(text, headV, tailV, linesV, full)
		if serr != nil {
			return "", serr
		}
		stub.put(key, readStubEntry{sha: sha, lines: len(splitlinesPy(text)), mtimeNs: mtimeNs, size: sizeStat})
		return out, nil
	case "grep":
		patV, hasPat := obj.Get("pattern")
		if !hasPat {
			return "", keyErr("pattern")
		}
		pat, e1 := reqString(patV, "pattern")
		if e1 != nil {
			return "", e1
		}
		files, e2 := reqFilesField(obj)
		if e2 != nil {
			return "", e2
		}
		ic := false
		if v, has := obj.Get("ignore_case"); has {
			ic = pyTruthy(v)
		} else if v, has := obj.Get("i"); has {
			ic = pyTruthy(v)
		}
		maxI := int64(200)
		mv, hasMax := obj.Get("max")
		if !hasMax {
			mv, hasMax = obj.Get("max_matches")
		}
		if hasMax {
			gv, gerr := pyIntValue(mv)
			if gerr != nil {
				return "", gerr
			}
			maxI = gv
		}
		full := false
		if fv, has := obj.Get("full"); has {
			full = pyTruthy(fv)
		}
		globPat := ""
		if gv, has := obj.Get("glob"); has && gv != nil {
			if gs, ok := gv.(string); ok {
				globPat = gs
			} else {
				globPat = pyStr(gv)
			}
		}
		out, _, _, capped, gerr := coreGrep(pat, files, ic, maxI, full, globPat)
		if gerr != nil {
			return "", gerr
		}
		if out == "" {
			return "0 matches", nil
		}
		if capped {
			out += fmt.Sprintf("\n# capped at %d matches (max=0 for all)", maxI)
		}
		return out, nil
	case "hash":
		files, ferr := reqFilesField(obj)
		if ferr != nil {
			return "", ferr
		}
		return coreHash(files)
	case "check":
		files, ferr := reqFilesField(obj)
		if ferr != nil {
			return "", ferr
		}
		text, bad := coreCheck(files)
		if bad > 0 {
			return "", opErr(text)
		}
		return text, nil
	case "run":
		return coreRun(obj)
	default:
		return "", opErr(fmt.Sprintf("unknown op %s", pyReprStr(kind)))
	}
}

// ---- Unified diff (difflib-style, LCS based) ----

type opcode struct {
	tag    string
	i1, i2 int
	j1, j2 int
}

func lcsOpcodes(a, b []string) []opcode {
	n, m := len(a), len(b)
	if n == 0 && m == 0 {
		return nil
	}
	if int64(n+1)*int64(m+1) <= 4000000 {
		return lcsCore(a, b)
	}
	// Trim the common prefix/suffix so a small edit deep inside huge inputs
	// gets a minimal diff instead of the delete-all/insert-all fallback.
	pre := 0
	for pre < n && pre < m && a[pre] == b[pre] {
		pre++
	}
	suf := 0
	for suf < n-pre && suf < m-pre && a[n-1-suf] == b[m-1-suf] {
		suf++
	}
	an, bm := n-pre-suf, m-pre-suf
	if an == 0 && bm == 0 {
		return []opcode{{"equal", 0, n, 0, m}}
	}
	if int64(an+1)*int64(bm+1) <= 4000000 {
		var ops []opcode
		if pre > 0 {
			ops = append(ops, opcode{"equal", 0, pre, 0, pre})
		}
		for _, c := range lcsCore(a[pre:n-suf], b[pre:m-suf]) {
			ops = append(ops, opcode{c.tag, c.i1 + pre, c.i2 + pre, c.j1 + pre, c.j2 + pre})
		}
		if suf > 0 {
			ops = append(ops, opcode{"equal", n - suf, n, m - suf, m})
		}
		return ops
	}
	if equalLines(a, b) {
		return []opcode{{"equal", 0, n, 0, m}}
	}
	var ops []opcode
	if n > 0 {
		ops = append(ops, opcode{"delete", 0, n, 0, 0})
	}
	if m > 0 {
		ops = append(ops, opcode{"insert", n, n, 0, m})
	}
	return ops
}

func lcsCore(a, b []string) []opcode {
	n, m := len(a), len(b)
	// dp[i][j] = LCS length of a[i:], b[j:], stored flat at i*stride+j.
	stride := m + 1
	dp := make([]int, (n+1)*stride)
	at := func(i, j int) int { return dp[i*stride+j] }
	for i := n - 1; i >= 0; i-- {
		for j := m - 1; j >= 0; j-- {
			switch {
			case a[i] == b[j]:
				dp[i*stride+j] = at(i+1, j+1) + 1
			case at(i+1, j) >= at(i, j+1):
				dp[i*stride+j] = at(i+1, j)
			default:
				dp[i*stride+j] = at(i, j+1)
			}
		}
	}
	var ops []opcode
	push := func(tag string, i, j int) {
		if len(ops) > 0 && ops[len(ops)-1].tag == tag {
			last := &ops[len(ops)-1]
			if tag == "equal" {
				last.i2++
				last.j2++
			} else if tag == "delete" {
				last.i2++
			} else {
				last.j2++
			}
			return
		}
		switch tag {
		case "equal":
			ops = append(ops, opcode{tag, i, i + 1, j, j + 1})
		case "delete":
			ops = append(ops, opcode{tag, i, i + 1, j, j})
		default:
			ops = append(ops, opcode{tag, i, i, j, j + 1})
		}
	}
	i, j := 0, 0
	for i < n && j < m {
		if a[i] == b[j] {
			push("equal", i, j)
			i++
			j++
		} else if at(i+1, j) >= at(i, j+1) {
			push("delete", i, j)
			i++
		} else {
			push("insert", i, j)
			j++
		}
	}
	for ; i < n; i++ {
		push("delete", i, j)
	}
	for ; j < m; j++ {
		push("insert", i, j)
	}
	return ops
}

func equalLines(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func groupOpcodes(codes []opcode, n int) [][]opcode {
	if len(codes) == 0 {
		codes = []opcode{{"equal", 0, 1, 0, 1}}
	}
	if codes[0].tag == "equal" {
		c := codes[0]
		if c.i2-n > c.i1 {
			c.i1 = c.i2 - n
		}
		if c.j2-n > c.j1 {
			c.j1 = c.j2 - n
		}
		codes[0] = c
	}
	last := len(codes) - 1
	if codes[last].tag == "equal" {
		c := codes[last]
		if c.i1+n < c.i2 {
			c.i2 = c.i1 + n
		}
		if c.j1+n < c.j2 {
			c.j2 = c.j1 + n
		}
		codes[last] = c
	}
	nn := 2 * n
	var groups [][]opcode
	var group []opcode
	for _, c := range codes {
		if c.tag == "equal" && c.i2-c.i1 > nn {
			endI := c.i1 + n
			if c.i2 < endI {
				endI = c.i2
			}
			endJ := c.j1 + n
			if c.j2 < endJ {
				endJ = c.j2
			}
			group = append(group, opcode{"equal", c.i1, endI, c.j1, endJ})
			groups = append(groups, group)
			startI := c.i2 - n
			if startI < c.i1 {
				startI = c.i1
			}
			startJ := c.j2 - n
			if startJ < c.j1 {
				startJ = c.j1
			}
			group = []opcode{{"equal", startI, c.i2, startJ, c.j2}}
			continue
		}
		group = append(group, c)
	}
	if len(group) > 0 && !(len(group) == 1 && group[0].tag == "equal") {
		groups = append(groups, group)
	}
	return groups
}

func formatRange(i1, i2 int) string {
	beginning := i1 + 1
	length := i2 - i1
	if length == 1 {
		return strconv.Itoa(beginning)
	}
	if length == 0 {
		beginning--
	}
	return fmt.Sprintf("%d,%d", beginning, length)
}

func diffTerm(nl string) string {
	if nl == "\r\n" {
		return "\r\n"
	}
	return "\n"
}

func emitDiffContent(sb *strings.Builder, prefix byte, raw string, full bool, term string, unterminated bool) {
	content := strings.TrimSuffix(raw, "\n")
	if !full {
		content = elideLine(content)
	}
	lineTerm := term
	if unterminated {
		lineTerm = "\n"
	}
	sb.WriteByte(prefix)
	sb.WriteString(content)
	sb.WriteString(lineTerm)
}

func emitNoNLMarker(sb *strings.Builder, term string) {
	sb.WriteString("\\ No newline at end of file")
	sb.WriteString(term)
}

func unifiedDiff(oldText, newText, path string, full bool, nl string) string {
	term := diffTerm(nl)
	a := linesKeepEnds(toNL(oldText, "\n"))
	b := linesKeepEnds(toNL(newText, "\n"))
	oldMiss := len(a) > 0 && !strings.HasSuffix(a[len(a)-1], "\n")
	newMiss := len(b) > 0 && !strings.HasSuffix(b[len(b)-1], "\n")
	ops := lcsOpcodes(a, b)
	groups := groupOpcodes(ops, 3)
	var sb strings.Builder
	sb.WriteString("--- ")
	sb.WriteString(path)
	sb.WriteString(term)
	sb.WriteString("+++ ")
	sb.WriteString(path)
	sb.WriteString(term)
	for _, group := range groups {
		first := group[0]
		last := group[len(group)-1]
		sb.WriteString(fmt.Sprintf("@@ -%s +%s @@%s",
			formatRange(first.i1, last.i2), formatRange(first.j1, last.j2), term))
		for _, c := range group {
			switch c.tag {
			case "equal":
				for k := c.i1; k < c.i2; k++ {
					unterm := k == len(a)-1 && oldMiss
					emitDiffContent(&sb, ' ', a[k], full, term, unterm)
					if unterm {
						emitNoNLMarker(&sb, term)
					}
				}
			case "delete":
				for k := c.i1; k < c.i2; k++ {
					unterm := k == len(a)-1 && oldMiss
					emitDiffContent(&sb, '-', a[k], full, term, unterm)
					if unterm {
						emitNoNLMarker(&sb, term)
					}
				}
			case "insert":
				for k := c.j1; k < c.j2; k++ {
					unterm := k == len(b)-1 && newMiss
					emitDiffContent(&sb, '+', b[k], full, term, unterm)
					if unterm {
						emitNoNLMarker(&sb, term)
					}
				}
			}
		}
	}
	return sb.String()
}

func deletionDiff(path, origText string, full bool, nl string) string {
	term := diffTerm(nl)
	a := linesKeepEnds(toNL(origText, "\n"))
	var sb strings.Builder
	sb.WriteString("--- a/")
	sb.WriteString(path)
	sb.WriteString(term)
	sb.WriteString("+++ /dev/null")
	sb.WriteString(term)
	sb.WriteString(fmt.Sprintf("@@ -%s +%s @@%s", formatRange(0, len(a)), formatRange(0, 0), term))
	for k, raw := range a {
		unterm := k == len(a)-1 && !strings.HasSuffix(raw, "\n")
		emitDiffContent(&sb, '-', raw, full, term, unterm)
		if unterm {
			emitNoNLMarker(&sb, term)
		}
	}
	return sb.String()
}

func creationDiff(path, newText string, full bool, nl string) string {
	term := diffTerm(nl)
	b := linesKeepEnds(toNL(newText, "\n"))
	var sb strings.Builder
	sb.WriteString("--- /dev/null")
	sb.WriteString(term)
	sb.WriteString("+++ b/")
	sb.WriteString(path)
	sb.WriteString(term)
	sb.WriteString(fmt.Sprintf("@@ -%s +%s @@%s", formatRange(0, 0), formatRange(0, len(b)), term))
	for k, raw := range b {
		unterm := k == len(b)-1 && !strings.HasSuffix(raw, "\n")
		emitDiffContent(&sb, '+', raw, full, term, unterm)
		if unterm {
			emitNoNLMarker(&sb, term)
		}
	}
	return sb.String()
}

// ---- Batch (gauntlet SPEC: all-or-nothing, unified diff stdout) ----

type batchFile struct {
	display      string
	exists       bool
	origRaw      []byte
	origText     string
	style        string
	cur          string
	created      bool
	touched      bool
	lastOp       int
	lastKind     string
	backup       bool
	sync         bool
	enc          fileEnc
	deleted      bool
	renamedAway  bool
	isRenameDest bool
	deleteBackup bool
}

func (f *batchFile) effectiveExists() bool { return f.exists || f.created }

type renameRec struct {
	src *batchFile
	dst *batchFile
}

type batchCtx struct {
	files       map[string]*batchFile
	order       []string
	defaultPath string
	renames     []*renameRec
}

func commitRename(rec *renameRec, cliNoFsync bool) *xerr {
	src, dst := rec.src, rec.dst
	syncFlag := dst.sync && !cliNoFsync
	if dst.deleted {
		if src.exists || src.isRenameDest {
			if err := os.Remove(src.display); err != nil && !errors.Is(err, fs.ErrNotExist) {
				return osify(src.display, err)
			}
		}
		return nil
	}
	moveOK := src.exists && !src.isRenameDest && !dst.exists && src.cur == src.origText
	if moveOK {
		if err := os.MkdirAll(filepath.Dir(dst.display), 0777); err != nil {
			return osify(dst.display, err)
		}
		if err := os.Rename(src.display, dst.display); err == nil {
			if dst.cur != src.cur {
				if werr := writeAtomicEnc(dst.display, dst.cur, false, syncFlag, dst.enc); werr != nil {
					return werr
				}
			}
			return nil
		}
	}
	if werr := writeAtomicEnc(dst.display, dst.cur, false, syncFlag, dst.enc); werr != nil {
		return werr
	}
	if src.exists || src.isRenameDest {
		if err := os.Remove(src.display); err != nil && !errors.Is(err, fs.ErrNotExist) {
			return osify(src.display, err)
		}
	}
	return nil
}

func (bc *batchCtx) loadFor(pathStr string) (*batchFile, *xerr) {
	key := filepath.Clean(pathStr)
	if f, ok := bc.files[key]; ok {
		return f, nil
	}
	f := &batchFile{display: pathStr, style: "\n", backup: true, sync: true}
	raw, err := os.ReadFile(pathStr)
	if err == nil {
		text, enc, derr := decodeStrict(pathStr, raw)
		if derr != nil {
			return nil, derr
		}
		f.exists = true
		f.enc = enc
		f.origRaw = raw
		f.origText = text
		f.style = dominantNL(f.origText)
		f.cur = f.origText
	} else if !errors.Is(err, fs.ErrNotExist) {
		return nil, osify(pathStr, err)
	}
	bc.files[key] = f
	bc.order = append(bc.order, key)
	return f, nil
}

func batchFail(i int, kind, msg string) int {
	return fail(fmt.Sprintf("op%d (%s) failed: %s; file untouched", i, kind, msg))
}

func runBatch(payload interface{}, cliDryRun, cliNoBackup, cliNoFsync, cliDiff, cliFull bool, cliExpectHash, defaultPath string) int {
	mode := "sequential"
	dryRun := cliDryRun
	wantDiff := cliDiff
	fullDiff := cliFull
	var opsArr JArr
	switch p := payload.(type) {
	case *JObj:
		if mv, has := p.Get("mode"); has {
			ms, ok := mv.(string)
			if !ok {
				return fail("batch mode must be a string")
			}
			if ms != "sequential" && ms != "parallel" {
				return fail(fmt.Sprintf("unknown mode '%s'", ms))
			}
			mode = ms
		}
		if dv, has := p.Get("dry_run"); has {
			dryRun = dryRun || pyTruthy(dv)
		} else if dv, has := p.Get("dryRun"); has {
			dryRun = dryRun || pyTruthy(dv)
		}
		if dv, has := p.Get("diff"); has {
			wantDiff = wantDiff && pyTruthy(dv)
		}
		if fv, has := p.Get("full"); has {
			fullDiff = fullDiff || pyTruthy(fv)
		}
		ov, has := p.Get("ops")
		if !has {
			return fail("batch payload missing ops")
		}
		arr, ok := ov.(JArr)
		if !ok {
			return fail("ops must be a list")
		}
		opsArr = arr
	case JArr:
		opsArr = p
	default:
		return fail("batch payload must be an object or list")
	}
	var lockTargets []string
	if defaultPath != "" {
		lockTargets = append(lockTargets, defaultPath)
	}
	for _, opV := range opsArr {
		obj, isObj := opV.(*JObj)
		if !isObj {
			continue
		}
		if pv, has := obj.Get("path"); has {
			if s, ok := pv.(string); ok {
				lockTargets = append(lockTargets, s)
			}
		} else if fv, has := obj.Get("file"); has {
			if s, ok := fv.(string); ok {
				lockTargets = append(lockTargets, s)
			}
		}
		if kv, _ := obj.Get("op"); kv == "rename" {
			if to := renameDestOf(obj); to != "" {
				lockTargets = append(lockTargets, to)
			}
		}
	}
	rel, lerr := lockPaths(lockTargets)
	if lerr != nil {
		return cliMainCatch(lerr)
	}
	defer rel()
	bc := &batchCtx{files: map[string]*batchFile{}, defaultPath: defaultPath}
	hasDelRen := false
	if cliExpectHash != "" && defaultPath != "" {
		txt, raw, fenc, rerr := readTextEnc(defaultPath)
		if rerr != nil {
			return cliMainCatch(rerr)
		}
		if msg, bad := cliGuard(defaultPath, candHexes(raw, txt, fenc), cliExpectHash); bad {
			return fail(msg)
		}
	}
	for i, opV := range opsArr {
		obj, isObj := opV.(*JObj)
		if !isObj {
			return fail(fmt.Sprintf("op%d: unknown op %s; file untouched", i, pyReprVal(opV)))
		}
		kindV, hasKind := obj.Get("op")
		kindStr, isStr := kindV.(string)
		if !isStr {
			rv := kindV
			if !hasKind {
				rv = nil
			}
			return fail(fmt.Sprintf("op%d: unknown op %s; file untouched", i, pyReprVal(rv)))
		}
		kind := kindStr
		if kind != "replace" && kind != "regex" && kind != "json-set" && kind != "write" && kind != "append" && kind != "toml-set" && kind != "env-set" && kind != "delete" && kind != "rename" {
			return fail(fmt.Sprintf("op%d: unknown op %s; file untouched", i, pyReprStr(kind)))
		}
		pathStr := ""
		if pv, has := obj.Get("path"); has {
			s, ok := pv.(string)
			if !ok {
				return batchFail(i, kind, typeErr("path must be a string").Msg)
			}
			pathStr = s
		} else if fv, has := obj.Get("file"); has {
			s, ok := fv.(string)
			if !ok {
				return batchFail(i, kind, typeErr("path must be a string").Msg)
			}
			pathStr = s
		} else if bc.defaultPath != "" {
			pathStr = bc.defaultPath
		} else {
			return batchFail(i, kind, keyErr("path").Msg)
		}
		f, lerr := bc.loadFor(pathStr)
		if lerr != nil {
			return batchFail(i, kind, lerr.Msg)
		}
		if bv, has := obj.Get("backup"); has && !pyTruthy(bv) {
			f.backup = false
		}
		if sv, has := obj.Get("sync"); has && !pyTruthy(sv) {
			f.sync = false
		}
		f.touched = true
		f.lastOp = i
		f.lastKind = kind
		expect := optExpectHash(obj)
		guard := func() *xerr {
			if !pyTruthy(expect) {
				return nil
			}
			var rawB []byte
			if f.exists {
				rawB = f.origRaw
			}
			return guardCore(pathStr, candHexes(rawB, f.cur, f.enc), expect)
		}
		if f.deleted && kind != "delete" {
			return batchFail(i, kind, fmt.Sprintf("%s: file is deleted", pathStr))
		}
		switch kind {
		case "replace":
			if gerr := guard(); gerr != nil {
				return batchFail(i, kind, gerr.Msg)
			}
			if !f.effectiveExists() {
				return batchFail(i, kind, fileNotFoundErr(pathStr).Msg)
			}
			oldV, hasOld := obj.Get("old")
			if !hasOld {
				return batchFail(i, kind, keyErr("old").Msg)
			}
			newV, hasNew := obj.Get("new")
			if !hasNew {
				return batchFail(i, kind, keyErr("new").Msg)
			}
			oldS, ok1 := oldV.(string)
			if !ok1 {
				return batchFail(i, kind, typeErr("old must be a string").Msg)
			}
			newS, ok2 := newV.(string)
			if !ok2 {
				return batchFail(i, kind, typeErr("new must be a string").Msg)
			}
			countV, hasCount := obj.Get("count")
			if !hasCount {
				countV = "1"
			}
			sk, sn, cerr := parseCountVal(countV)
			if cerr != nil {
				return batchFail(i, kind, cerr.Msg)
			}
			res, _, aerr := applyReplace(f.cur, oldS, newS, sk, sn, f.style)
			if aerr != nil {
				return batchFail(i, kind, aerr.Msg)
			}
			f.cur = res
		case "regex":
			if gerr := guard(); gerr != nil {
				return batchFail(i, kind, gerr.Msg)
			}
			if !f.effectiveExists() {
				return batchFail(i, kind, fileNotFoundErr(pathStr).Msg)
			}
			patV, hasPat := obj.Get("pattern")
			if !hasPat {
				patV, hasPat = obj.Get("old")
			}
			if !hasPat {
				return batchFail(i, kind, keyErr("pattern").Msg)
			}
			newV, hasNew := obj.Get("new")
			if !hasNew {
				newV, hasNew = obj.Get("repl")
			}
			if !hasNew {
				newV, hasNew = obj.Get("replacement")
			}
			if !hasNew {
				return batchFail(i, kind, keyErr("new").Msg)
			}
			patS, ok1 := patV.(string)
			if !ok1 {
				return batchFail(i, kind, typeErr("pattern must be a string").Msg)
			}
			newS, ok2 := newV.(string)
			if !ok2 {
				return batchFail(i, kind, typeErr("new must be a string").Msg)
			}
			countV, hasCount := obj.Get("count")
			if !hasCount {
				countV = "1"
			}
			sk, sn, cerr := parseCountVal(countV)
			if cerr != nil {
				return batchFail(i, kind, cerr.Msg)
			}
			res, _, aerr := applyRegex(f.cur, patS, newS, sk, sn, f.style)
			if aerr != nil {
				return batchFail(i, kind, aerr.Msg)
			}
			f.cur = res
		case "json-set":
			if gerr := guard(); gerr != nil {
				return batchFail(i, kind, gerr.Msg)
			}
			if !f.effectiveExists() {
				return batchFail(i, kind, fileNotFoundErr(pathStr).Msg)
			}
			keyV, hasKey := obj.Get("key")
			if !hasKey {
				return batchFail(i, kind, keyErr("key").Msg)
			}
			valV, _ := obj.Get("value")
			typeV, hasType := obj.Get("type")
			if !hasType {
				typeV = "auto"
			}
			res, aerr := applyJSONSet(f.cur, keyV, valV, typeV)
			if aerr != nil {
				return batchFail(i, kind, aerr.Msg)
			}
			f.cur = res
		case "write":
			if f.effectiveExists() {
				if gerr := guard(); gerr != nil {
					return batchFail(i, kind, gerr.Msg)
				}
			}
			text, ferr := resolveFrag(obj)
			if ferr != nil {
				return batchFail(i, kind, ferr.Msg)
			}
			f.cur = text
			f.created = true
		case "append":
			if gerr := guard(); gerr != nil {
				return batchFail(i, kind, gerr.Msg)
			}
			if !f.effectiveExists() {
				return batchFail(i, kind, fileNotFoundErr(pathStr).Msg)
			}
			frag, ferr := resolveFrag(obj)
			if ferr != nil {
				return batchFail(i, kind, ferr.Msg)
			}
			f.cur = f.cur + toNL(frag, f.style)
		case "toml-set":
			if gerr := guard(); gerr != nil {
				return batchFail(i, kind, gerr.Msg)
			}
			if !f.effectiveExists() {
				return batchFail(i, kind, fileNotFoundErr(pathStr).Msg)
			}
			keyV, hasKey := obj.Get("key")
			if !hasKey {
				return batchFail(i, kind, keyErr("key").Msg)
			}
			valV, _ := obj.Get("value")
			typeV, hasType := obj.Get("type")
			if !hasType {
				typeV = "auto"
			}
			res, aerr := applyTOMLSet(f.cur, keyV, valV, typeV)
			if aerr != nil {
				return batchFail(i, kind, aerr.Msg)
			}
			f.cur = res
		case "env-set":
			if gerr := guard(); gerr != nil {
				return batchFail(i, kind, gerr.Msg)
			}
			if !f.effectiveExists() {
				return batchFail(i, kind, fileNotFoundErr(pathStr).Msg)
			}
			keyV, hasKey := obj.Get("key")
			if !hasKey {
				return batchFail(i, kind, keyErr("key").Msg)
			}
			valV, _ := obj.Get("value")
			typeV, hasType := obj.Get("type")
			if !hasType {
				typeV = "auto"
			}
			res, aerr := applyEnvSet(f.cur, keyV, valV, typeV)
			if aerr != nil {
				return batchFail(i, kind, aerr.Msg)
			}
			f.cur = res
		case "delete":
			if f.deleted {
				return batchFail(i, kind, fmt.Sprintf("%s: file is deleted", pathStr))
			}
			if gerr := guard(); gerr != nil {
				return batchFail(i, kind, gerr.Msg)
			}
			if !f.effectiveExists() {
				return batchFail(i, kind, fileNotFoundErr(pathStr).Msg)
			}
			delBackup := true
			if bv, has := obj.Get("backup"); has {
				delBackup = pyTruthy(bv)
			}
			f.deleted = true
			f.deleteBackup = delBackup
			hasDelRen = true
		case "rename":
			toV, hasTo := obj.Get("to")
			if !hasTo {
				toV, hasTo = obj.Get("dest")
			}
			if !hasTo {
				toV, hasTo = obj.Get("target")
			}
			if !hasTo {
				return batchFail(i, kind, keyErr("to").Msg)
			}
			toStr, okTo := toV.(string)
			if !okTo {
				return batchFail(i, kind, typeErr("to must be a string").Msg)
			}
			if gerr := guard(); gerr != nil {
				return batchFail(i, kind, gerr.Msg)
			}
			if !f.effectiveExists() {
				return batchFail(i, kind, fileNotFoundErr(pathStr).Msg)
			}
			fromKey := filepath.Clean(pathStr)
			toKey := filepath.Clean(toStr)
			if fromKey == toKey {
				return batchFail(i, kind, fmt.Sprintf("%s: destination exists: %s", pathStr, toStr))
			}
			dst, inState := bc.files[toKey]
			if inState {
				if !dst.deleted && dst.effectiveExists() {
					return batchFail(i, kind, fmt.Sprintf("%s: destination exists: %s", pathStr, toStr))
				}
				if !dst.deleted && !dst.effectiveExists() {
					if _, err := os.Lstat(toStr); err == nil {
						return batchFail(i, kind, fmt.Sprintf("%s: destination exists: %s", pathStr, toStr))
					}
				}
			} else {
				if _, err := os.Lstat(toStr); err == nil {
					return batchFail(i, kind, fmt.Sprintf("%s: destination exists: %s", pathStr, toStr))
				} else if err != nil && !errors.Is(err, fs.ErrNotExist) {
					return batchFail(i, kind, osify(toStr, err).Msg)
				}
				var lerr *xerr
				dst, lerr = bc.loadFor(toStr)
				if lerr != nil {
					return batchFail(i, kind, lerr.Msg)
				}
			}
			dst.cur = f.cur
			dst.enc = f.enc
			dst.style = f.style
			dst.created = true
			dst.isRenameDest = true
			dst.backup = false
			dst.sync = f.sync
			dst.touched = true
			dst.lastOp = i
			dst.lastKind = kind
			dst.deleted = false
			dst.renamedAway = false
			f.deleted = true
			f.renamedAway = true
			hasDelRen = true
			bc.renames = append(bc.renames, &renameRec{f, dst})
		}
	}
	// Final JSON parse-check per touched .json file.
	for _, key := range bc.order {
		f := bc.files[key]
		if !f.touched {
			continue
		}
		if jerr := checkJSON(f.display, f.cur); jerr != nil {
			return batchFail(f.lastOp, f.lastKind, jerr.Msg)
		}
	}
	for _, key := range bc.order {
		f := bc.files[key]
		if f.deleted {
			continue
		}
		willWrite := f.isRenameDest || (f.created && !f.exists) || f.cur != f.origText
		if !willWrite {
			continue
		}
		body := f.cur
		if strings.HasPrefix(body, "\ufeff") {
			body = body[len("\ufeff"):]
		}
		if f.enc == encLatin1 && !canEncodeLatin1(body) {
			return batchFail(f.lastOp, f.lastKind, fmt.Sprintf("%s: cannot encode as latin-1 text", f.display))
		}
	}
	if wantDiff {
		for _, key := range bc.order {
			f := bc.files[key]
			if f.deleted {
				if f.exists {
					io.WriteString(os.Stdout, deletionDiff(f.display, f.origText, fullDiff, f.style))
				}
				continue
			}
			if f.isRenameDest && !f.exists {
				io.WriteString(os.Stdout, creationDiff(f.display, f.cur, fullDiff, f.style))
				continue
			}
			isChanged := (f.created && !f.exists) || f.cur != f.origText
			if isChanged {
				io.WriteString(os.Stdout, unifiedDiff(f.origText, f.cur, f.display, fullDiff, f.style))
			}
		}
	}
	if dryRun {
		return 0
	}
	writeOne := func(f *batchFile) *xerr {
		var orig []byte
		if f.exists {
			orig = f.origRaw
		}
		return writeAtomicEnc(f.display, f.cur, f.backup && !cliNoBackup, f.sync && !cliNoFsync, f.enc, orig)
	}
	var normal []*batchFile
	for _, key := range bc.order {
		f := bc.files[key]
		if f.deleted || f.isRenameDest {
			continue
		}
		if (f.created && !f.exists) || f.cur != f.origText {
			normal = append(normal, f)
		}
	}
	if mode == "sequential" || hasDelRen {
		for _, f := range normal {
			if werr := writeOne(f); werr != nil {
				return fail(werr.Msg)
			}
		}
		for _, key := range bc.order {
			f := bc.files[key]
			if !f.deleted || f.renamedAway || !f.exists {
				continue
			}
			if werr := doDeletePath(f.display, f.deleteBackup && !cliNoBackup); werr != nil {
				return fail(werr.Msg)
			}
		}
		for _, rec := range bc.renames {
			if werr := commitRename(rec, cliNoFsync); werr != nil {
				return fail(werr.Msg)
			}
		}
		return 0
	}
	var wg sync.WaitGroup
	sem := make(chan struct{}, 8)
	var mu sync.Mutex
	var firstErr *xerr
	for _, f := range normal {
		f := f
		wg.Add(1)
		sem <- struct{}{}
		go func() {
			defer wg.Done()
			defer func() { <-sem }()
			if werr := writeOne(f); werr != nil {
				mu.Lock()
				if firstErr == nil {
					firstErr = werr
				}
				mu.Unlock()
			}
		}()
	}
	wg.Wait()
	if firstErr != nil {
		return fail(firstErr.Msg)
	}
	return 0
}

// ---- CLI plumbing ----

func fail(msg string) int {
	fmt.Fprintf(os.Stderr, "edit.py: error: %s\n", msg)
	return 2
}

func cliMainCatch(e *xerr) int {
	if e.Class == "JSONDecodeError" {
		return fail("JSON parse error, file untouched: " + e.Msg)
	}
	return fail(e.Msg)
}

func usageErr(msg string) int { return fail(msg) }

const usageText = `usage: edit.py [-h] {strip-bom,write,append,replace,json-set,batch,check,read,grep,hash,exec,serve,toml-set,env-set,delete,rename,glob,regex} ...

BOM-proof atomic editor + read/write/exec wrapper (v3).

commands:
  strip-bom  write  append  replace  json-set (set)  batch
  check      read   grep    hash     exec             serve
  toml-set   env-set delete rename    glob           regex
`

type flagSpec struct {
	Long       string
	Dest       string
	TakesValue bool
	Short      byte
}

type parsedArgs struct {
	pos        []string
	vals       map[string]string
	valPresent map[string]bool
	bools      map[string]bool
	help       bool
	errMsg     string
}

func (p *parsedArgs) v(dest string) (string, bool) {
	s, ok := p.vals[dest]
	return s, p.valPresent[dest] && ok
}

func (p *parsedArgs) b(dest string) bool { return p.bools[dest] }

func (p *parsedArgs) expectHash() string {
	s, _ := p.vals["expect_hash"]
	return s
}

func parseArgs(args []string, specs []flagSpec, literalSlots int) *parsedArgs {
	p := &parsedArgs{vals: map[string]string{}, valPresent: map[string]bool{}, bools: map[string]bool{}}
	byLong := map[string]flagSpec{}
	byShort := map[byte]flagSpec{}
	for _, sp := range specs {
		byLong[sp.Long] = sp
		if sp.Short != 0 {
			byShort[sp.Short] = sp
		}
	}
	resolveLong := func(name string) (flagSpec, string) {
		if sp, ok := byLong[name]; ok {
			return sp, ""
		}
		var cands []flagSpec
		for _, sp := range specs {
			if strings.HasPrefix(sp.Long, name) {
				cands = append(cands, sp)
			}
		}
		if len(cands) == 1 {
			return cands[0], ""
		}
		if len(cands) > 1 {
			names := make([]string, len(cands))
			for i, c := range cands {
				names[i] = "--" + c.Long
			}
			return flagSpec{}, fmt.Sprintf("ambiguous option: --%s could match %s", name, strings.Join(names, ", "))
		}
		if name == "help" {
			return flagSpec{}, "__help__"
		}
		return flagSpec{}, "unknown"
	}
	endFlags := false
	i := 0
	for i < len(args) {
		tok := args[i]
		if endFlags {
			p.pos = append(p.pos, tok)
			i++
			continue
		}
		if tok == "--" {
			endFlags = true
			i++
			continue
		}
		if strings.HasPrefix(tok, "--") && len(tok) > 2 {
			body := tok[2:]
			name, val := body, ""
			hasEq := false
			if eq := strings.Index(body, "="); eq >= 0 {
				name, val, hasEq = body[:eq], body[eq+1:], true
			}
			sp, rerr := resolveLong(name)
			if rerr == "__help__" {
				p.help = true
				return p
			}
			if rerr == "unknown" {
				if len(p.pos) < literalSlots {
					p.pos = append(p.pos, tok)
					i++
					continue
				}
				p.errMsg = "unrecognized arguments: " + tok
				return p
			}
			if rerr != "" {
				if len(p.pos) < literalSlots {
					p.pos = append(p.pos, tok)
					i++
					continue
				}
				p.errMsg = rerr
				return p
			}
			if sp.TakesValue {
				if hasEq {
					p.vals[sp.Dest] = val
					p.valPresent[sp.Dest] = true
				} else {
					if i+1 >= len(args) {
						p.errMsg = fmt.Sprintf("argument --%s: expected one argument", sp.Long)
						return p
					}
					p.vals[sp.Dest] = args[i+1]
					p.valPresent[sp.Dest] = true
					i++
				}
			} else {
				p.bools[sp.Dest] = true
			}
			i++
			continue
		}
		if strings.HasPrefix(tok, "-") && tok != "-" && len(tok) >= 2 {
			if len(p.pos) < literalSlots {
				unknownShort := false
				charsPre := tok[1:]
				for ciPre := 0; ciPre < len(charsPre); ciPre++ {
					chPre := charsPre[ciPre]
					if chPre == 'h' {
						if _, okPre := byShort['h']; !okPre {
							break
						}
					}
					spPre, okPre2 := byShort[chPre]
					if !okPre2 {
						unknownShort = true
						break
					}
					if spPre.TakesValue {
						break
					}
				}
				if unknownShort {
					p.pos = append(p.pos, tok)
					i++
					continue
				}
			}
			chars := tok[1:]
			consumedNext := false
			failed := false
			for ci := 0; ci < len(chars); ci++ {
				ch := chars[ci]
				if ch == 'h' {
					if _, ok := byShort['h']; !ok {
						p.help = true
						return p
					}
				}
				sp, ok := byShort[ch]
				if !ok {
					p.errMsg = "unrecognized arguments: -" + string(ch)
					failed = true
					break
				}
				if sp.TakesValue {
					rest := chars[ci+1:]
					rest = strings.TrimPrefix(rest, "=")
					if rest != "" {
						p.vals[sp.Dest] = rest
						p.valPresent[sp.Dest] = true
					} else {
						if i+1 >= len(args) {
							p.errMsg = fmt.Sprintf("argument -%s: expected one argument", string(ch))
							failed = true
							break
						}
						p.vals[sp.Dest] = args[i+1]
						p.valPresent[sp.Dest] = true
						consumedNext = true
					}
					break
				}
				p.bools[sp.Dest] = true
			}
			if failed {
				return p
			}
			i++
			if consumedNext {
				i++
			}
			continue
		}
		p.pos = append(p.pos, tok)
		i++
	}
	return p
}

func parseArgInt(val, flagDisplay string) (int64, string) {
	cs, ok := pyParseInt(val)
	if !ok {
		return 0, fmt.Sprintf("argument %s: invalid int value: '%s'", flagDisplay, val)
	}
	return clampParseInt64(cs), ""
}

func extrasErr(p *parsedArgs, n int) string {
	if len(p.pos) > n {
		return "unrecognized arguments: " + strings.Join(p.pos[n:], " ")
	}
	return ""
}

// ---- CLI ops ----

func opStripBom(files []string) int {
	rel, lerr := lockPaths(files)
	if lerr != nil {
		return cliMainCatch(lerr)
	}
	defer rel()
	for _, path := range files {
		raw, err := os.ReadFile(path)
		if err != nil {
			return cliMainCatch(osify(path, err))
		}
		if bytes.HasPrefix(raw, utf16LEBOM) || bytes.HasPrefix(raw, utf16BEBOM) {
			text, ok := decodeUTF16Strict(raw, sniffEnc(raw))
			if !ok {
				return cliMainCatch(opErr(fmt.Sprintf("%s: cannot decode as utf-16 text", path)))
			}
			if werr := writeAtomic(path, text, false, true); werr != nil {
				return cliMainCatch(werr)
			}
			fmt.Printf("%s: BOM stripped\n", path)
		} else if bytes.HasPrefix(raw, bomBytes) {
			text := stripBOMStr(string(raw))
			if werr := writeAtomic(path, text, false, true); werr != nil {
				return cliMainCatch(werr)
			}
			fmt.Printf("%s: BOM stripped\n", path)
		} else {
			fmt.Printf("%s: no BOM\n", path)
		}
	}
	return 0
}

func cliSourceText(p *parsedArgs) (string, bool, *xerr) {
	if t, has := p.v("text"); has {
		return t, true, nil
	}
	if f, has := p.v("from_file"); has {
		text, err := fragText(f)
		if err != nil {
			return "", false, err
		}
		return text, true, nil
	}
	return "", false, nil
}

func opWriteCLI(file string, p *parsedArgs) int {
	rel, lerr := lockPaths([]string{file})
	if lerr != nil {
		return cliMainCatch(lerr)
	}
	defer rel()
	text, have, serr := cliSourceText(p)
	if serr != nil {
		return cliMainCatch(serr)
	}
	if !have {
		return fail("write needs --from FILE or --text TEXT")
	}
	enc := encUTF8
	if _, serr2 := os.Stat(file); serr2 == nil {
		origText, raw, fenc, rerr := readTextEnc(file)
		if rerr != nil {
			return cliMainCatch(rerr)
		}
		enc = fenc
		if msg, bad := cliGuardE(file, raw, origText, enc, p.expectHash()); bad {
			return fail(msg)
		}
	}
	if jerr := checkJSON(file, text); jerr != nil {
		return cliMainCatch(jerr)
	}
	if werr := writeAtomicEnc(file, text, !p.b("no_backup"), !p.b("no_fsync"), enc); werr != nil {
		return cliMainCatch(werr)
	}
	fmt.Printf("%s: written (%d bytes, no BOM)\n", file, len(text))
	return 0
}

func opAppendCLI(file string, p *parsedArgs) int {
	rel, lerr := lockPaths([]string{file})
	if lerr != nil {
		return cliMainCatch(lerr)
	}
	defer rel()
	text, raw, enc, rerr := readTextEnc(file)
	if rerr != nil {
		return cliMainCatch(rerr)
	}
	if msg, bad := cliGuardE(file, raw, text, enc, p.expectHash()); bad {
		return fail(msg)
	}
	frag, have, serr := cliSourceText(p)
	if serr != nil {
		return cliMainCatch(serr)
	}
	if !have {
		return fail("append needs --from FILE or --text TEXT")
	}
	fragNL := toNL(frag, dominantNL(text))
	newText := text + fragNL
	if jerr := checkJSON(file, newText); jerr != nil {
		return cliMainCatch(jerr)
	}
	if werr := writeAtomicEnc(file, newText, !p.b("no_backup"), !p.b("no_fsync"), enc); werr != nil {
		return cliMainCatch(werr)
	}
	fmt.Printf("%s: appended %d bytes\n", file, len(fragNL))
	return 0
}

func opReplaceCLI(file string, p *parsedArgs, posOld string, hasPosOld bool, posNew string, hasPosNew bool) int {
	rel, lerr := lockPaths([]string{file})
	if lerr != nil {
		return cliMainCatch(lerr)
	}
	defer rel()
	text, raw, enc, rerr := readTextEnc(file)
	if rerr != nil {
		return cliMainCatch(rerr)
	}
	if msg, bad := cliGuardE(file, raw, text, enc, p.expectHash()); bad {
		return fail(msg)
	}
	nl := dominantNL(text)
	resolve := func(pos string, hasPos bool, flagDest, fileDest string) (string, bool, *xerr) {
		if hasPos {
			return pos, true, nil
		}
		if fv, has := p.v(flagDest); has {
			return fv, true, nil
		}
		if ff, has := p.v(fileDest); has {
			t, err := fragText(ff)
			if err != nil {
				return "", false, err
			}
			return t, true, nil
		}
		return "", false, nil
	}
	oldS, haveOld, oerr := resolve(posOld, hasPosOld, "old", "old_file")
	if oerr != nil {
		return cliMainCatch(oerr)
	}
	if !haveOld {
		return usageErr("replace needs OLD or --old/--old-file")
	}
	newS, haveNew, nerr := resolve(posNew, hasPosNew, "new", "new_file")
	if nerr != nil {
		return cliMainCatch(nerr)
	}
	if !haveNew {
		return usageErr("replace needs NEW or --new/--new-file")
	}
	countStr := "1"
	if cs, has := p.v("count"); has {
		countStr = cs
	}
	sk, sn, cerr := parseCountStr(countStr)
	if cerr != nil {
		return fail(fmt.Sprintf("%s: count guard failed (%s); file untouched", file, cerr.Msg))
	}
	result, found, aerr := applyReplace(text, oldS, newS, sk, sn, nl)
	if aerr != nil {
		return fail(fmt.Sprintf("%s: count guard failed (%s); file untouched", file, aerr.Msg))
	}
	if jerr := checkJSON(file, result); jerr != nil {
		return cliMainCatch(jerr)
	}
	if p.b("dry_run") {
		fmt.Printf("%s: dry-run OK, %d replacement(s) would apply\n", file, found)
		return 0
	}
	if werr := writeAtomicEnc(file, result, !p.b("no_backup"), !p.b("no_fsync"), enc); werr != nil {
		return cliMainCatch(werr)
	}
	fmt.Printf("%s: %d replacement(s) applied\n", file, found)
	return 0
}

func opRegexCLI(file string, p *parsedArgs) int {
	rel, lerr := lockPaths([]string{file})
	if lerr != nil {
		return cliMainCatch(lerr)
	}
	defer rel()
	text, raw, enc, rerr := readTextEnc(file)
	if rerr != nil {
		return cliMainCatch(rerr)
	}
	if msg, bad := cliGuardE(file, raw, text, enc, p.expectHash()); bad {
		return fail(msg)
	}
	patS, havePat := "", false
	if fv, has := p.v("pattern_att"); has {
		patS, havePat = fv, true
	} else if len(p.pos) >= 2 {
		patS, havePat = p.pos[1], true
	}
	newS, haveNew := "", false
	if nv, has := p.v("new"); has {
		newS, haveNew = nv, true
	} else if len(p.pos) >= 3 {
		newS, haveNew = p.pos[2], true
	}
	if !havePat || !haveNew {
		return fail("regex needs PATTERN REPL")
	}
	countStr := "1"
	if cs, has := p.v("count"); has {
		countStr = cs
	}
	sk, sn, cerr := parseCountStr(countStr)
	if cerr != nil {
		return fail(fmt.Sprintf("%s: count guard failed (%s); file untouched", file, cerr.Msg))
	}
	nl := dominantNL(text)
	result, found, aerr := applyRegex(text, patS, newS, sk, sn, nl)
	if aerr != nil {
		return fail(aerr.Msg + "; file untouched")
	}
	if jerr := checkJSON(file, result); jerr != nil {
		return cliMainCatch(jerr)
	}
	if p.b("dry_run") {
		io.WriteString(os.Stdout, unifiedDiff(text, result, file, false, nl))
		return 0
	}
	if werr := writeAtomicEnc(file, result, !p.b("no_backup"), !p.b("no_fsync"), enc); werr != nil {
		return cliMainCatch(werr)
	}
	fmt.Printf("%s: %d replacement(s) applied\n", file, found)
	return 0
}

func opGlobCLI(p *parsedArgs) int {
	root := "."
	if rv, has := p.v("root"); has && rv != "" {
		root = rv
	}
	results := coreGlob(p.pos, root)
	if len(results) == 0 {
		return 1
	}
	for _, r := range results {
		fmt.Println(r)
	}
	return 0
}

func opSetCLI(file, key, value, typeName string, p *parsedArgs) int {
	rel, lerr := lockPaths([]string{file})
	if lerr != nil {
		return cliMainCatch(lerr)
	}
	defer rel()
	text, raw, enc, rerr := readTextEnc(file)
	if rerr != nil {
		return cliMainCatch(rerr)
	}
	if msg, bad := cliGuardE(file, raw, text, enc, p.expectHash()); bad {
		return fail(msg)
	}
	out, aerr := applyJSONSet(text, key, value, typeName)
	if aerr != nil {
		return fail(fmt.Sprintf("%s: %s; file untouched", file, aerr.Msg))
	}
	if jerr := checkJSON(file, out); jerr != nil {
		return cliMainCatch(jerr)
	}
	if p.b("dry_run") {
		fmt.Printf("%s: dry-run OK, would set %s\n", file, key)
		return 0
	}
	if werr := writeAtomicEnc(file, out, !p.b("no_backup"), !p.b("no_fsync"), enc); werr != nil {
		return cliMainCatch(werr)
	}
	fmt.Printf("%s: set %s\n", file, key)
	return 0
}

func opTomlEnvCLI(file, key, value, typeName string, p *parsedArgs, apply func(string, interface{}, interface{}, interface{}) (string, *xerr)) int {
	rel, lerr := lockPaths([]string{file})
	if lerr != nil {
		return cliMainCatch(lerr)
	}
	defer rel()
	text, raw, enc, rerr := readTextEnc(file)
	if rerr != nil {
		return cliMainCatch(rerr)
	}
	if msg, bad := cliGuardE(file, raw, text, enc, p.expectHash()); bad {
		return fail(msg)
	}
	out, aerr := apply(text, key, value, typeName)
	if aerr != nil {
		return fail(fmt.Sprintf("%s: %s; file untouched", file, aerr.Msg))
	}
	if jerr := checkJSON(file, out); jerr != nil {
		return cliMainCatch(jerr)
	}
	if p.b("dry_run") {
		fmt.Printf("%s: dry-run OK, would set %s\n", file, key)
		return 0
	}
	if werr := writeAtomicEnc(file, out, !p.b("no_backup"), !p.b("no_fsync"), enc); werr != nil {
		return cliMainCatch(werr)
	}
	fmt.Printf("%s: set %s\n", file, key)
	return 0
}

func opDeleteCLI(file string, p *parsedArgs) int {
	rel, lerr := lockPaths([]string{file})
	if lerr != nil {
		return cliMainCatch(lerr)
	}
	defer rel()
	lst, err := os.Lstat(file)
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return fail(fileNotFoundErr(file).Msg)
		}
		return cliMainCatch(osify(file, err))
	}
	if lst.IsDir() {
		return fail(fmt.Sprintf("%s: is a directory", file))
	}
	if exp := p.expectHash(); exp != "" {
		raw, rerr := os.ReadFile(file)
		if rerr != nil {
			return cliMainCatch(osify(file, rerr))
		}
		if msg, bad := cliGuard(file, []string{sha256Hex(raw)}, exp); bad {
			return fail(msg)
		}
	}
	if werr := doDeletePath(file, !p.b("no_backup")); werr != nil {
		return cliMainCatch(werr)
	}
	fmt.Printf("%s: deleted\n", file)
	return 0
}

func opRenameCLI(from, to string, p *parsedArgs) int {
	rel, lerr := lockPaths([]string{from, to})
	if lerr != nil {
		return cliMainCatch(lerr)
	}
	defer rel()
	if _, err := os.Lstat(from); err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return fail(fileNotFoundErr(from).Msg)
		}
		return cliMainCatch(osify(from, err))
	}
	if exp := p.expectHash(); exp != "" {
		raw, rerr := os.ReadFile(from)
		if rerr != nil {
			return cliMainCatch(osify(from, rerr))
		}
		if msg, bad := cliGuard(from, []string{sha256Hex(raw)}, exp); bad {
			return fail(msg)
		}
	}
	if werr := doRenamePath(from, to); werr != nil {
		return cliMainCatch(werr)
	}
	fmt.Printf("renamed %s to %s\n", from, to)
	return 0
}

func readPayloadText(opsSrc string) (string, *xerr) {
	if opsSrc == "-" {
		b, err := io.ReadAll(os.Stdin)
		if err != nil {
			return "", &xerr{Class: "OSError", Msg: err.Error()}
		}
		return stripBOMStr(string(b)), nil
	}
	return fragText(opsSrc)
}

// parseOpsPayload accepts a JSON document (object/list) or JSONL ops.
func parseOpsPayload(data string) (interface{}, *xerr) {
	v, jerr := parseJSONDoc(data)
	if jerr == nil {
		return v, nil
	}
	t := strings.TrimSpace(data)
	if t == "" {
		return nil, jerr
	}
	var ops JArr
	okAll := true
	for _, line := range splitlinesPy(t) {
		if strings.TrimSpace(line) == "" {
			continue
		}
		lv, lerr := parseJSONDoc(line)
		if lerr != nil {
			okAll = false
			break
		}
		ops = append(ops, lv)
	}
	if okAll && len(ops) > 0 {
		return ops, nil
	}
	return nil, jerr
}

func opBatchCLI(p *parsedArgs) int {
	opsSrc, hasOps := p.v("ops")
	if !hasOps {
		return usageErr("the following arguments are required: --ops")
	}
	if len(p.pos) > 1 {
		return usageErr("unrecognized arguments: " + strings.Join(p.pos[1:], " "))
	}
	defaultPath := ""
	if len(p.pos) == 1 {
		defaultPath = p.pos[0]
	}
	data, rerr := readPayloadText(opsSrc)
	if rerr != nil {
		return cliMainCatch(rerr)
	}
	payload, jerr := parseOpsPayload(data)
	if jerr != nil {
		return cliMainCatch(jerr)
	}
	return runBatch(payload, p.b("dry_run"), p.b("no_backup"), p.b("no_fsync"), !p.b("no_diff"), p.b("full"), p.expectHash(), defaultPath)
}

func opCheckCLI(files []string) int {
	text, bad := coreCheck(files)
	fmt.Println(text)
	if bad > 0 {
		return 1
	}
	return 0
}

func opReadCLI(file string, p *parsedArgs) int {
	var headV, tailV, linesV interface{}
	if hv, has := p.v("head"); has {
		n, emsg := parseArgInt(hv, "--head")
		if emsg != "" {
			return usageErr(emsg)
		}
		headV = JNum(strconv.FormatInt(n, 10))
	}
	if tv, has := p.v("tail"); has {
		n, emsg := parseArgInt(tv, "--tail")
		if emsg != "" {
			return usageErr(emsg)
		}
		tailV = JNum(strconv.FormatInt(n, 10))
	}
	if lv, has := p.v("lines"); has {
		linesV = lv
	}
	out, xerr := coreRead(file, headV, tailV, linesV, p.b("full"))
	if xerr != nil {
		return fail(xerr.Msg)
	}
	io.WriteString(os.Stdout, out)
	return 0
}

func opGrepCLI(pattern string, files []string, p *parsedArgs) int {
	maxI := int64(200)
	if mv, has := p.v("max"); has {
		n, emsg := parseArgInt(mv, "--max")
		if emsg != "" {
			return usageErr(emsg)
		}
		maxI = n
	}
	globPat, _ := p.v("glob")
	out, count, skipped, capped, gerr := coreGrep(pattern, files, p.b("ignore_case"), maxI, p.b("full"), globPat)
	if gerr != nil {
		return fail(gerr.Msg)
	}
	if out != "" {
		fmt.Println(out)
	}
	for _, fp := range skipped {
		fmt.Fprintf(os.Stderr, "edit.py: skipped binary %s\n", fp)
	}
	if capped {
		fmt.Fprintf(os.Stderr, "# grep capped at %d matches (use --max=0 for all matches)\n", maxI)
	}
	if count > 0 {
		return 0
	}
	return 1
}

func opHashCLI(files []string) int {
	out, xerr := coreHash(files)
	if xerr != nil {
		return cliMainCatch(xerr)
	}
	fmt.Println(out)
	return 0
}

// ---- Exec (incumbent multi-file runner) ----

func loadOps(source string) ([]interface{}, *xerr) {
	data, rerr := readPayloadText(source)
	if rerr != nil {
		return nil, rerr
	}
	t := strings.TrimSpace(data)
	if strings.HasPrefix(t, "[") {
		v, jerr := parseJSONDoc(t)
		if jerr != nil {
			return nil, jerr
		}
		arr, ok := v.(JArr)
		if !ok {
			return nil, opErr("ops JSON must be a list")
		}
		return []interface{}(arr), nil
	}
	var ops []interface{}
	for _, line := range splitlinesPy(t) {
		if strings.TrimSpace(line) == "" {
			continue
		}
		lv, lerr := parseJSONDoc(line)
		if lerr != nil {
			return nil, lerr
		}
		ops = append(ops, lv)
	}
	return ops, nil
}

func execKindDisplay(opV interface{}) string {
	obj, ok := opV.(*JObj)
	if !ok {
		return "?"
	}
	v, has := obj.Get("op")
	if !has {
		return "?"
	}
	return pyStr(v)
}

type execResult struct {
	idx  int
	kind string
	ok   bool
	out  string
	ms   int64
}

func runOne(i int, opV interface{}) execResult {
	t0 := time.Now()
	kind := execKindDisplay(opV)
	out, xerr := executeOp(opV)
	ms := int64(math.Round(time.Since(t0).Seconds() * 1000))
	if xerr != nil {
		return execResult{i, kind, false, xerr.Class + ": " + xerr.Msg, ms}
	}
	return execResult{i, kind, true, out, ms}
}

func opExecCLI(p *parsedArgs) int {
	opsSrc, hasOps := p.v("ops")
	if !hasOps {
		return usageErr("the following arguments are required: --ops")
	}
	if len(p.pos) > 0 {
		return usageErr("unrecognized arguments: " + strings.Join(p.pos, " "))
	}
	mode := "sequential"
	if mv, has := p.v("mode"); has {
		mode = mv
	}
	if mode != "sequential" && mode != "parallel" {
		return usageErr(fmt.Sprintf("argument --mode: invalid choice: '%s' (choose from 'sequential', 'parallel')", mode))
	}
	workers := int64(8)
	if wv, has := p.v("workers"); has {
		n, emsg := parseArgInt(wv, "--workers")
		if emsg != "" {
			return usageErr(emsg)
		}
		workers = n
	}
	continueOnError := p.b("continue_on_error")
	ops, lerr := loadOps(opsSrc)
	if lerr != nil {
		return fail("cannot load ops: " + lerr.Msg)
	}
	if mode == "parallel" {
		seen := map[string]int{}
		for i, opV := range ops {
			obj, ok := opV.(*JObj)
			if !ok {
				continue
			}
			kv, _ := obj.Get("op")
			ks, _ := kv.(string)
			isWrite := ks == "replace" || ks == "regex" || ks == "json-set" || ks == "write" || ks == "append" || ks == "toml-set" || ks == "env-set" || ks == "delete" || ks == "rename"
			if !isWrite {
				continue
			}
			fv, hasF := fileFieldOf(obj)
			key := "absent"
			if hasF {
				if s, ok := fv.(string); ok {
					key = "s:" + s
				} else {
					key = "p:" + pyStr(fv)
				}
			}
			if prev, exists := seen[key]; exists {
				return fail(fmt.Sprintf("parallel mode: ops %d and %d both write %s; refused before executing anything",
					prev, i, pyStr(fv)))
			}
			seen[key] = i
		}
	}
	results := make([]execResult, len(ops))
	okCount := 0
	word := func(ok bool) string {
		if ok {
			return "OK"
		}
		return "FAIL"
	}
	if mode == "sequential" {
		stopped := false
		for i, opV := range ops {
			if stopped {
				results[i] = execResult{i, execKindDisplay(opV), false, "SKIPPED (earlier failure)", 0}
				continue
			}
			r := runOne(i, opV)
			results[i] = r
			fmt.Printf("[%d] %s %s %dms\n", r.idx, r.kind, word(r.ok), r.ms)
			if r.ok {
				okCount++
			} else if !continueOnError {
				stopped = true
			}
		}
	} else {
		nw := workers
		if nw < 1 {
			nw = 1
		}
		sem := make(chan struct{}, nw)
		var wg sync.WaitGroup
		var mu sync.Mutex
		var printMu sync.Mutex
		for i, opV := range ops {
			wg.Add(1)
			sem <- struct{}{}
			go func(i int, opV interface{}) {
				defer wg.Done()
				defer func() { <-sem }()
				r := runOne(i, opV)
				mu.Lock()
				results[i] = r
				if r.ok {
					okCount++
				}
				mu.Unlock()
				printMu.Lock()
				fmt.Printf("[%d] %s %s %dms\n", r.idx, r.kind, word(r.ok), r.ms)
				printMu.Unlock()
			}(i, opV)
		}
		wg.Wait()
	}
	for _, r := range results {
		if !r.ok {
			fmt.Printf("  op%d %s: %s\n", r.idx, r.kind, truncRunes(r.out, 400))
		}
	}
	fmt.Printf("exec: %d/%d ok mode=%s\n", okCount, len(ops), mode)
	if okCount == len(ops) {
		return 0
	}
	return 1
}

// ---- Serve (JSONL loop) ----

func opServeCLI() int {
	reader := bufio.NewReader(os.Stdin)
	stubCache := newReadStubCache()
	var mu sync.Mutex
	emit := func(line string) {
		mu.Lock()
		io.WriteString(os.Stdout, line)
		mu.Unlock()
	}
	handle := func(req *JObj) string {
		t0 := time.Now()
		out, xerr := executeOpCached(req, stubCache)
		ms := math.Round(time.Since(t0).Seconds()*1000*10) / 10
		msStr := strconv.FormatFloat(ms, 'f', 1, 64)
		idV, hasID := req.Get("id")
		idStr := "null"
		if hasID {
			idStr = encCompact(idV)
		}
		if xerr != nil {
			return fmt.Sprintf("{\"id\": %s, \"ok\": false, \"error\": %s, \"ms\": %s}\n",
				idStr, pyEncStr(xerr.Class+": "+xerr.Msg), msStr)
		}
		return fmt.Sprintf("{\"id\": %s, \"ok\": true, \"out\": %s, \"ms\": %s}\n",
			idStr, pyEncStr(out), msStr)
	}
	jobs := make(chan func() string, 64)
	var wg sync.WaitGroup
	for w := 0; w < 8; w++ {
		go func() {
			for job := range jobs {
				emit(job())
				wg.Done()
			}
		}()
	}
	for {
		lineBytes, rerr := reader.ReadBytes('\n')
		line := strings.TrimSpace(stripBOMStr(string(lineBytes)))
		if line != "" {
			v, jerr := parseJSONDoc(line)
			if jerr != nil {
				emit("{\"id\": null, \"ok\": false, \"error\": \"bad json request\"}\n")
			} else if obj, ok := v.(*JObj); !ok {
				emit("{\"id\": null, \"ok\": false, \"error\": \"bad json request\"}\n")
			} else {
				asyncV, _ := obj.Get("async")
				if pyTruthy(asyncV) {
					o := obj
					wg.Add(1)
					jobs <- func() string { return handle(o) }
				} else {
					emit(handle(obj))
				}
			}
		}
		if rerr != nil {
			break
		}
	}
	close(jobs)
	wg.Wait()
	return 0
}

// ---- Dispatch ----

var hashFlagSpecs = []flagSpec{
	{Long: "expect-hash", Dest: "expect_hash", TakesValue: true},
	{Long: "hash", Dest: "expect_hash", TakesValue: true},
}

func withHash(specs ...flagSpec) []flagSpec {
	out := append([]flagSpec{}, specs...)
	return append(out, hashFlagSpecs...)
}

func run(argv []string) int {
	if len(argv) == 0 {
		fmt.Fprint(os.Stderr, usageText)
		return 2
	}
	cmd := argv[0]
	rest := argv[1:]
	if cmd == "-h" || cmd == "--help" {
		fmt.Print(usageText)
		return 0
	}
	var specs []flagSpec
	switch cmd {
	case "strip-bom":
		specs = nil
	case "write", "append":
		specs = withHash(
			flagSpec{Long: "from", Dest: "from_file", TakesValue: true},
			flagSpec{Long: "text", Dest: "text", TakesValue: true},
			flagSpec{Long: "no-backup", Dest: "no_backup"},
			flagSpec{Long: "no-fsync", Dest: "no_fsync"},
		)
	case "replace":
		specs = withHash(
			flagSpec{Long: "old", Dest: "old", TakesValue: true},
			flagSpec{Long: "new", Dest: "new", TakesValue: true},
			flagSpec{Long: "old-file", Dest: "old_file", TakesValue: true},
			flagSpec{Long: "new-file", Dest: "new_file", TakesValue: true},
			flagSpec{Long: "count", Dest: "count", TakesValue: true},
			flagSpec{Long: "dry-run", Dest: "dry_run"},
			flagSpec{Long: "no-backup", Dest: "no_backup"},
			flagSpec{Long: "no-fsync", Dest: "no_fsync"},
		)
	case "json-set", "set":
		specs = withHash(
			flagSpec{Long: "type", Dest: "type", TakesValue: true},
			flagSpec{Long: "dry-run", Dest: "dry_run"},
			flagSpec{Long: "no-backup", Dest: "no_backup"},
			flagSpec{Long: "no-fsync", Dest: "no_fsync"},
		)
	case "toml-set", "env-set":
		specs = withHash(
			flagSpec{Long: "type", Dest: "type", TakesValue: true},
			flagSpec{Long: "dry-run", Dest: "dry_run"},
			flagSpec{Long: "no-backup", Dest: "no_backup"},
			flagSpec{Long: "no-fsync", Dest: "no_fsync"},
		)
	case "delete":
		specs = withHash(
			flagSpec{Long: "no-backup", Dest: "no_backup"},
		)
	case "rename":
		specs = withHash()
	case "batch":
		specs = withHash(
			flagSpec{Long: "ops", Dest: "ops", TakesValue: true},
			flagSpec{Long: "dry-run", Dest: "dry_run"},
			flagSpec{Long: "no-backup", Dest: "no_backup"},
			flagSpec{Long: "no-fsync", Dest: "no_fsync"},
			flagSpec{Long: "no-diff", Dest: "no_diff"},
			flagSpec{Long: "full", Dest: "full"},
		)
	case "check", "hash", "serve":
		specs = nil
	case "read":
		specs = []flagSpec{
			{Long: "head", Dest: "head", TakesValue: true},
			{Long: "tail", Dest: "tail", TakesValue: true},
			{Long: "lines", Dest: "lines", TakesValue: true},
			{Long: "full", Dest: "full"},
		}
	case "grep":
		specs = []flagSpec{
			{Long: "ignore-case", Dest: "ignore_case", Short: 'i'},
			{Long: "max", Dest: "max", TakesValue: true},
			{Long: "glob", Dest: "glob", TakesValue: true},
			{Long: "full", Dest: "full"},
		}
	case "glob":
		specs = []flagSpec{
			{Long: "root", Dest: "root", TakesValue: true},
		}
	case "regex":
		specs = withHash(
			flagSpec{Long: "pattern", Dest: "pattern_att", TakesValue: true},
			flagSpec{Long: "repl", Dest: "new", TakesValue: true},
			flagSpec{Long: "new", Dest: "new", TakesValue: true},
			flagSpec{Long: "count", Dest: "count", TakesValue: true},
			flagSpec{Long: "dry-run", Dest: "dry_run"},
			flagSpec{Long: "no-backup", Dest: "no_backup"},
			flagSpec{Long: "no-fsync", Dest: "no_fsync"},
		)
	case "exec":
		specs = []flagSpec{
			{Long: "ops", Dest: "ops", TakesValue: true},
			{Long: "mode", Dest: "mode", TakesValue: true},
			{Long: "workers", Dest: "workers", TakesValue: true},
			{Long: "continue-on-error", Dest: "continue_on_error"},
		}
	default:
		return usageErr(fmt.Sprintf("argument op: invalid choice: '%s' (choose from 'strip-bom', 'write', 'append', 'replace', 'json-set', 'batch', 'check', 'read', 'grep', 'hash', 'exec', 'serve', 'toml-set', 'env-set', 'delete', 'rename', 'glob', 'regex')", cmd))
	}
	// v6.1 arity-literal slots per subcommand (see SPEC.md Flag-collision fix).
	literalSlots := 0
	switch cmd {
	case "strip-bom":
		literalSlots = 1 << 30
	case "write", "append", "delete", "read", "batch", "grep":
		literalSlots = 1
	case "rename":
		literalSlots = 2
	case "replace", "json-set", "set", "toml-set", "env-set", "regex":
		literalSlots = 3
	}
	p := parseArgs(rest, specs, literalSlots)
	if p.help {
		fmt.Print(usageText)
		return 0
	}
	if p.errMsg != "" {
		return usageErr(p.errMsg)
	}
	switch cmd {
	case "strip-bom":
		if len(p.pos) < 1 {
			return usageErr("the following arguments are required: files")
		}
		return opStripBom(p.pos)
	case "write":
		if len(p.pos) < 1 {
			return usageErr("the following arguments are required: file")
		}
		if em := extrasErr(p, 1); em != "" {
			return usageErr(em)
		}
		return opWriteCLI(p.pos[0], p)
	case "append":
		if len(p.pos) < 1 {
			return usageErr("the following arguments are required: file")
		}
		if em := extrasErr(p, 1); em != "" {
			return usageErr(em)
		}
		return opAppendCLI(p.pos[0], p)
	case "replace":
		if len(p.pos) < 1 {
			return usageErr("the following arguments are required: file")
		}
		if em := extrasErr(p, 3); em != "" {
			return usageErr(em)
		}
		posOld, hasPosOld := "", len(p.pos) >= 2
		if hasPosOld {
			posOld = p.pos[1]
		}
		posNew, hasPosNew := "", len(p.pos) >= 3
		if hasPosNew {
			posNew = p.pos[2]
		}
		return opReplaceCLI(p.pos[0], p, posOld, hasPosOld, posNew, hasPosNew)
	case "json-set", "set":
		if len(p.pos) < 3 {
			return usageErr("the following arguments are required: file, key, value")
		}
		if em := extrasErr(p, 3); em != "" {
			return usageErr(em)
		}
		typeName := "auto"
		if tv, has := p.v("type"); has {
			typeName = tv
		}
		switch typeName {
		case "auto", "str", "int", "bool", "float":
		default:
			return usageErr(fmt.Sprintf("argument --type: invalid choice: '%s' (choose from 'auto', 'str', 'int', 'bool', 'float')", typeName))
		}
		return opSetCLI(p.pos[0], p.pos[1], p.pos[2], typeName, p)
	case "toml-set", "env-set":
		if len(p.pos) < 3 {
			return usageErr("the following arguments are required: file, key, value")
		}
		if em := extrasErr(p, 3); em != "" {
			return usageErr(em)
		}
		typeName := "auto"
		if tv, has := p.v("type"); has {
			typeName = tv
		}
		switch typeName {
		case "auto", "str", "int", "bool", "float":
		default:
			return usageErr(fmt.Sprintf("argument --type: invalid choice: '%s' (choose from 'auto', 'str', 'int', 'bool', 'float')", typeName))
		}
		if cmd == "toml-set" {
			return opTomlEnvCLI(p.pos[0], p.pos[1], p.pos[2], typeName, p, applyTOMLSet)
		}
		return opTomlEnvCLI(p.pos[0], p.pos[1], p.pos[2], typeName, p, applyEnvSet)
	case "delete":
		if len(p.pos) < 1 {
			return usageErr("the following arguments are required: file")
		}
		if em := extrasErr(p, 1); em != "" {
			return usageErr(em)
		}
		return opDeleteCLI(p.pos[0], p)
	case "rename":
		if len(p.pos) < 2 {
			return usageErr("the following arguments are required: from, to")
		}
		if em := extrasErr(p, 2); em != "" {
			return usageErr(em)
		}
		return opRenameCLI(p.pos[0], p.pos[1], p)
	case "batch":
		return opBatchCLI(p)
	case "check":
		if len(p.pos) < 1 {
			return usageErr("the following arguments are required: files")
		}
		return opCheckCLI(p.pos)
	case "read":
		if len(p.pos) < 1 {
			return usageErr("the following arguments are required: file")
		}
		if em := extrasErr(p, 1); em != "" {
			return usageErr(em)
		}
		return opReadCLI(p.pos[0], p)
	case "grep":
		if len(p.pos) < 2 {
			return usageErr("the following arguments are required: pattern, files")
		}
		return opGrepCLI(p.pos[0], p.pos[1:], p)
	case "glob":
		if len(p.pos) < 1 {
			return usageErr("the following arguments are required: patterns")
		}
		return opGlobCLI(p)
	case "regex":
		if len(p.pos) < 1 {
			return usageErr("the following arguments are required: file")
		}
		if em := extrasErr(p, 3); em != "" {
			return usageErr(em)
		}
		return opRegexCLI(p.pos[0], p)
	case "hash":
		if len(p.pos) < 1 {
			return usageErr("the following arguments are required: files")
		}
		return opHashCLI(p.pos)
	case "exec":
		return opExecCLI(p)
	case "serve":
		if len(p.pos) > 0 {
			return usageErr("unrecognized arguments: " + strings.Join(p.pos, " "))
		}
		return opServeCLI()
	}
	return 2
}

func main() {
	os.Exit(run(os.Args[1:]))
}
