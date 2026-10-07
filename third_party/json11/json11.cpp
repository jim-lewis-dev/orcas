/* Copyright (c) 2013 Dropbox, Inc.
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in
 * all copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
 * THE SOFTWARE.
 */

#include "json11.hpp"
#include <cassert>
#include <charconv>
#include <cstdint>
#include <cmath>
#include <cstdlib>
#include <cstdio>
#include <limits>

namespace json11 {

static const int max_depth = 200;

using std::string;
using std::vector;
using std::map;
using std::make_shared;
using std::initializer_list;
using std::move;

/* Helper for representing null - just a do-nothing struct, plus comparison
 * operators so the helpers in JsonValue work. We can't use nullptr_t because
 * it may not be orderable.
 */
struct NullStruct {
    bool operator==(NullStruct) const { return true; }
    bool operator<(NullStruct) const { return false; }
};

/* * * * * * * * * * * * * * * * * * * *
 * Serialization
 */

static void dump(NullStruct, string &out) {
    out += "null";
}

static void dump(double value, string &out) {
    if (std::isfinite(value)) {
        char buf[64];
        const auto result = std::to_chars(buf, buf + sizeof buf, value,
                                         std::chars_format::general,
                                         std::numeric_limits<double>::max_digits10);
        out.append(buf, result.ptr);
    } else {
        out += "null";
    }
}

static void dump(int value, string &out) {
    char buf[32];
    snprintf(buf, sizeof buf, "%d", value);
    out += buf;
}

static void dump(bool value, string &out) {
    out += value ? "true" : "false";
}

static void dump(const string &value, string &out) {
    out += '"';
    for (size_t i = 0; i < value.length(); i++) {
        const char ch = value[i];
        if (ch == '\\') {
            out += "\\\\";
        } else if (ch == '"') {
            out += "\\\"";
        } else if (ch == '\b') {
            out += "\\b";
        } else if (ch == '\f') {
            out += "\\f";
        } else if (ch == '\n') {
            out += "\\n";
        } else if (ch == '\r') {
            out += "\\r";
        } else if (ch == '\t') {
            out += "\\t";
        } else if (static_cast<uint8_t>(ch) <= 0x1f) {
            char buf[8];
            snprintf(buf, sizeof buf, "\\u%04x", ch);
            out += buf;
        } else if (i + 2 < value.size() && static_cast<uint8_t>(ch) == 0xe2 && static_cast<uint8_t>(value[i+1]) == 0x80
                   && static_cast<uint8_t>(value[i+2]) == 0xa8) {
            out += "\\u2028";
            i += 2;
        } else if (i + 2 < value.size() && static_cast<uint8_t>(ch) == 0xe2 && static_cast<uint8_t>(value[i+1]) == 0x80
                   && static_cast<uint8_t>(value[i+2]) == 0xa9) {
            out += "\\u2029";
            i += 2;
        } else {
            out += ch;
        }
    }
    out += '"';
}

static void dump(const Json::array &values, string &out) {
    bool first = true;
    out += "[";
    for (const auto &value : values) {
        if (!first)
            out += ", ";
        value.dump(out);
        first = false;
    }
    out += "]";
}

static void dump(const Json::object &values, string &out) {
    bool first = true;
    out += "{";
    for (const auto &kv : values) {
        if (!first)
            out += ", ";
        dump(kv.first, out);
        out += ": ";
        kv.second.dump(out);
        first = false;
    }
    out += "}";
}

void Json::dump(string &out) const {
    m_ptr->dump(out);
}

/* * * * * * * * * * * * * * * * * * * *
 * Value wrappers
 */

template <Json::Type tag, typename T>
class Value : public JsonValue {
protected:

    // Constructors
    explicit Value(const T &value) : m_value(value) {}
    explicit Value(T &&value)      : m_value(move(value)) {}

    // Get type tag
    Json::Type type() const override {
        return tag;
    }

    // Comparisons
    bool equals(const JsonValue * other) const override {
        return m_value == static_cast<const Value<tag, T> *>(other)->m_value;
    }
    bool less(const JsonValue * other) const override {
        return m_value < static_cast<const Value<tag, T> *>(other)->m_value;
    }

    const T m_value;
    void dump(string &out) const override { json11::dump(m_value, out); }
};

class JsonDouble final : public Value<Json::NUMBER, double> {
    const bool m_integer;
    double number_value() const override { return m_value; }
    bool is_integer() const override { return m_integer; }
    int int_value() const override {
        if (!std::isfinite(m_value) || m_value < std::numeric_limits<int>::min() ||
            m_value > std::numeric_limits<int>::max()) return 0;
        return static_cast<int>(m_value);
    }
    bool equals(const JsonValue * other) const override { return m_value == other->number_value(); }
    bool less(const JsonValue * other)   const override { return m_value <  other->number_value(); }
public:
    explicit JsonDouble(double value)
        : Value(value), m_integer(std::isfinite(value) && std::trunc(value) == value) {}
    JsonDouble(double value, bool integer) : Value(value), m_integer(integer) {}
};

class JsonInt final : public Value<Json::NUMBER, int> {
    double number_value() const override { return m_value; }
    bool is_integer() const override { return true; }
    int int_value() const override { return m_value; }
    bool equals(const JsonValue * other) const override { return m_value == other->number_value(); }
    bool less(const JsonValue * other)   const override { return m_value <  other->number_value(); }
public:
    explicit JsonInt(int value) : Value(value) {}
};

class JsonBoolean final : public Value<Json::BOOL, bool> {
    bool bool_value() const override { return m_value; }
public:
    explicit JsonBoolean(bool value) : Value(value) {}
};

class JsonString final : public Value<Json::STRING, string> {
    const string &string_value() const override { return m_value; }
public:
    explicit JsonString(const string &value) : Value(value) {}
    explicit JsonString(string &&value)      : Value(move(value)) {}
};

class JsonArray final : public Value<Json::ARRAY, Json::array> {
    const Json::array &array_items() const override { return m_value; }
    const Json & operator[](size_t i) const override;
public:
    explicit JsonArray(const Json::array &value) : Value(value) {}
    explicit JsonArray(Json::array &&value)      : Value(move(value)) {}
};

class JsonObject final : public Value<Json::OBJECT, Json::object> {
    const Json::object &object_items() const override { return m_value; }
    const Json & operator[](const string &key) const override;
public:
    explicit JsonObject(const Json::object &value) : Value(value) {}
    explicit JsonObject(Json::object &&value)      : Value(move(value)) {}
};

class JsonNull final : public Value<Json::NUL, NullStruct> {
public:
    JsonNull() : Value({}) {}
};

/* * * * * * * * * * * * * * * * * * * *
 * Static globals - static-init-safe
 */
struct Statics {
    const std::shared_ptr<JsonValue> null = make_shared<JsonNull>();
    const std::shared_ptr<JsonValue> t = make_shared<JsonBoolean>(true);
    const std::shared_ptr<JsonValue> f = make_shared<JsonBoolean>(false);
    const string empty_string;
    const vector<Json> empty_vector;
    const map<string, Json> empty_map;
    Statics() {}
};

static const Statics & statics() {
    static const Statics s {};
    return s;
}

static const Json & static_null() {
    // This has to be separate, not in Statics, because Json() accesses statics().null.
    static const Json json_null;
    return json_null;
}

/* * * * * * * * * * * * * * * * * * * *
 * Constructors
 */

Json::Json() noexcept                  : m_ptr(statics().null) {}
Json::Json(std::nullptr_t) noexcept    : m_ptr(statics().null) {}
Json::Json(double value)               : m_ptr(make_shared<JsonDouble>(value)) {}
Json::Json(double value, bool integer) : m_ptr(make_shared<JsonDouble>(value, integer)) {}
Json::Json(int value)                  : m_ptr(make_shared<JsonInt>(value)) {}
Json::Json(bool value)                 : m_ptr(value ? statics().t : statics().f) {}
Json::Json(const string &value)        : m_ptr(make_shared<JsonString>(value)) {}
Json::Json(string &&value)             : m_ptr(make_shared<JsonString>(move(value))) {}
Json::Json(const char * value)         : m_ptr(make_shared<JsonString>(value)) {}
Json::Json(const Json::array &values)  : m_ptr(make_shared<JsonArray>(values)) {}
Json::Json(Json::array &&values)       : m_ptr(make_shared<JsonArray>(move(values))) {}
Json::Json(const Json::object &values) : m_ptr(make_shared<JsonObject>(values)) {}
Json::Json(Json::object &&values)      : m_ptr(make_shared<JsonObject>(move(values))) {}

/* * * * * * * * * * * * * * * * * * * *
 * Accessors
 */

Json::Type Json::type()                           const { return m_ptr->type();         }
double Json::number_value()                       const { return m_ptr->number_value(); }
bool Json::is_integer()                          const { return m_ptr->is_integer();   }
int Json::int_value()                             const { return m_ptr->int_value();    }
bool Json::bool_value()                           const { return m_ptr->bool_value();   }
const string & Json::string_value()               const { return m_ptr->string_value(); }
const vector<Json> & Json::array_items()          const { return m_ptr->array_items();  }
const map<string, Json> & Json::object_items()    const { return m_ptr->object_items(); }
const Json & Json::operator[] (size_t i)          const { return (*m_ptr)[i];           }
const Json & Json::operator[] (const string &key) const { return (*m_ptr)[key];         }

double                    JsonValue::number_value()              const { return 0; }
bool                      JsonValue::is_integer()                const { return false; }
int                       JsonValue::int_value()                 const { return 0; }
bool                      JsonValue::bool_value()                const { return false; }
const string &            JsonValue::string_value()              const { return statics().empty_string; }
const vector<Json> &      JsonValue::array_items()               const { return statics().empty_vector; }
const map<string, Json> & JsonValue::object_items()              const { return statics().empty_map; }
const Json &              JsonValue::operator[] (size_t)         const { return static_null(); }
const Json &              JsonValue::operator[] (const string &) const { return static_null(); }

const Json & JsonObject::operator[] (const string &key) const {
    auto iter = m_value.find(key);
    return (iter == m_value.end()) ? static_null() : iter->second;
}
const Json & JsonArray::operator[] (size_t i) const {
    if (i >= m_value.size()) return static_null();
    else return m_value[i];
}

/* * * * * * * * * * * * * * * * * * * *
 * Comparison
 */

bool Json::operator== (const Json &other) const {
    if (m_ptr == other.m_ptr)
        return true;
    if (m_ptr->type() != other.m_ptr->type())
        return false;

    return m_ptr->equals(other.m_ptr.get());
}

bool Json::operator< (const Json &other) const {
    if (m_ptr == other.m_ptr)
        return false;
    if (m_ptr->type() != other.m_ptr->type())
        return m_ptr->type() < other.m_ptr->type();

    return m_ptr->less(other.m_ptr.get());
}

/* * * * * * * * * * * * * * * * * * * *
 * Parsing
 */

/* esc(c)
 *
 * Format char c suitable for printing in an error message.
 */
static inline string esc(char c) {
    char buf[12];
    if (static_cast<uint8_t>(c) >= 0x20 && static_cast<uint8_t>(c) <= 0x7f) {
        snprintf(buf, sizeof buf, "'%c' (%d)", c, c);
    } else {
        snprintf(buf, sizeof buf, "(%d)", c);
    }
    return string(buf);
}

static inline bool in_range(long x, long lower, long upper) {
    return (x >= lower && x <= upper);
}

// JSON text is UTF-8. Check the entire input, including comments in COMMENTS mode,
// before decoding strings; overlong forms and encoded surrogates are not Unicode.
static bool valid_utf8(const string &text, size_t &bad_pos) {
    for (size_t pos = 0; pos < text.size();) {
        const auto lead = static_cast<unsigned char>(text[pos]);
        if (lead <= 0x7f) { ++pos; continue; }
        unsigned count = 0, point = 0, minimum = 0;
        if (lead >= 0xc2 && lead <= 0xdf) { count = 2; point = lead & 0x1f; minimum = 0x80; }
        else if (lead >= 0xe0 && lead <= 0xef) { count = 3; point = lead & 0x0f; minimum = 0x800; }
        else if (lead >= 0xf0 && lead <= 0xf4) { count = 4; point = lead & 0x07; minimum = 0x10000; }
        else { bad_pos = pos; return false; }
        if (text.size() - pos < count) { bad_pos = pos; return false; }
        for (unsigned k = 1; k < count; ++k) {
            const auto next = static_cast<unsigned char>(text[pos + k]);
            if (next < 0x80 || next > 0xbf) { bad_pos = pos + k; return false; }
            point = (point << 6) | (next & 0x3f);
        }
        if (point < minimum || point > 0x10ffff || (point >= 0xd800 && point <= 0xdfff)) {
            bad_pos = pos;
            return false;
        }
        pos += count;
    }
    return true;
}

/* JsonParser
 *
 * Object that tracks all state of an in-progress parse.
 */
struct JsonParser final {

    /* State
     */
    const string &str;
    size_t i;
    string &err;
    bool failed;
    const JsonParse strategy;

    /* fail(msg, err_ret = Json())
     *
     * Mark this parse as failed.
     */
    Json fail(string &&msg) {
        return fail(move(msg), Json());
    }

    template <typename T>
    T fail(string &&msg, const T err_ret) {
        if (!failed)
            err = std::move(msg);
        failed = true;
        return err_ret;
    }

    /* consume_whitespace()
     *
     * Advance until the current character is non-whitespace.
     */
    void consume_whitespace() {
        while (i < str.size() && (str[i] == ' ' || str[i] == '\r' || str[i] == '\n' || str[i] == '\t'))
            i++;
    }

    /* consume_comment()
     *
     * Advance comments (c-style inline and multiline).
     */
    bool consume_comment() {
      bool comment_found = false;
      if (i < str.size() && str[i] == '/') {
        i++;
        if (i == str.size())
          return fail("unexpected end of input after start of comment", false);
        if (str[i] == '/') { // inline comment
          i++;
          // advance until next line, or end of input
          while (i < str.size() && str[i] != '\n') {
            i++;
          }
          comment_found = true;
        }
        else if (str[i] == '*') { // multiline comment
          i++;
          // advance until closing tokens
          while (i + 1 < str.size() && !(str[i] == '*' && str[i+1] == '/')) {
            i++;
          }
          if (i + 1 >= str.size())
            return fail("unexpected end of input inside multi-line comment", false);
          i += 2;
          comment_found = true;
        }
        else
          return fail("malformed comment", false);
      }
      return comment_found;
    }

    /* consume_garbage()
     *
     * Advance until the current character is non-whitespace and non-comment.
     */
    void consume_garbage() {
      consume_whitespace();
      if(strategy == JsonParse::COMMENTS) {
        bool comment_found = false;
        do {
          comment_found = consume_comment();
          if (failed) return;
          consume_whitespace();
        }
        while(comment_found);
      }
    }

    /* get_next_token()
     *
     * Return the next non-whitespace character. If the end of the input is reached,
     * flag an error and return 0.
     */
    char get_next_token() {
        consume_garbage();
        if (failed) return static_cast<char>(0);
        if (i >= str.size())
            return fail("unexpected end of input", static_cast<char>(0));

        return str[i++];
    }

    /* encode_utf8(pt, out)
     *
     * Encode pt as UTF-8 and add it to out.
     */
    void encode_utf8(long pt, string & out) {
        if (pt < 0)
            return;

        if (pt < 0x80) {
            out += static_cast<char>(pt);
        } else if (pt < 0x800) {
            out += static_cast<char>((pt >> 6) | 0xC0);
            out += static_cast<char>((pt & 0x3F) | 0x80);
        } else if (pt < 0x10000) {
            out += static_cast<char>((pt >> 12) | 0xE0);
            out += static_cast<char>(((pt >> 6) & 0x3F) | 0x80);
            out += static_cast<char>((pt & 0x3F) | 0x80);
        } else {
            out += static_cast<char>((pt >> 18) | 0xF0);
            out += static_cast<char>(((pt >> 12) & 0x3F) | 0x80);
            out += static_cast<char>(((pt >> 6) & 0x3F) | 0x80);
            out += static_cast<char>((pt & 0x3F) | 0x80);
        }
    }

    /* parse_string()
     *
     * Parse a string, starting at the current position.
     */
    bool parse_code_unit(unsigned &point) {
        if (str.size() - i < 4)
            return fail("incomplete \\u escape", false);
        point = 0;
        for (unsigned k = 0; k < 4; ++k) {
            const char digit = str[i++];
            unsigned value;
            if (digit >= '0' && digit <= '9') value = digit - '0';
            else if (digit >= 'a' && digit <= 'f') value = digit - 'a' + 10;
            else if (digit >= 'A' && digit <= 'F') value = digit - 'A' + 10;
            else return fail("invalid hexadecimal digit in \\u escape", false);
            point = (point << 4) | value;
        }
        return true;
    }

    string parse_string() {
        string out;
        while (i < str.size()) {
            const char ch = str[i++];
            if (ch == '"') return out;
            if (static_cast<unsigned char>(ch) <= 0x1f)
                return fail("unescaped " + esc(ch) + " in string", "");
            // Raw bytes are known to be valid UTF-8 from the input check.
            if (ch != '\\') { out += ch; continue; }
            if (i == str.size())
                return fail("unexpected end of input in string escape", "");
            const char escaped = str[i++];
            if (escaped == 'u') {
                unsigned point;
                if (!parse_code_unit(point)) return "";
                if (point >= 0xd800 && point <= 0xdbff) {
                    if (str.size() - i < 2 || str[i] != '\\' || str[i + 1] != 'u')
                        return fail("unpaired high surrogate in string", "");
                    i += 2;
                    unsigned low;
                    if (!parse_code_unit(low)) return "";
                    if (low < 0xdc00 || low > 0xdfff)
                        return fail("unpaired high surrogate in string", "");
                    point = 0x10000 + ((point - 0xd800) << 10) + low - 0xdc00;
                } else if (point >= 0xdc00 && point <= 0xdfff) {
                    return fail("unpaired low surrogate in string", "");
                }
                encode_utf8(point, out);
            } else if (escaped == 'b') out += '\b';
            else if (escaped == 'f') out += '\f';
            else if (escaped == 'n') out += '\n';
            else if (escaped == 'r') out += '\r';
            else if (escaped == 't') out += '\t';
            else if (escaped == '"' || escaped == '\\' || escaped == '/') out += escaped;
            else return fail("invalid escape character " + esc(escaped), "");
        }
        return fail("unexpected end of input in string", "");
    }

    /* parse_number()
     *
     * Parse a double.
     */
    Json parse_number() {
        const size_t start_pos = i;
        const bool negative = str[i] == '-';
        if (negative) ++i;
        const size_t integer_begin = i;
        const auto digit = [this]() {
            return i < str.size() && str[i] >= '0' && str[i] <= '9';
        };
        if (i < str.size() && str[i] == '0') {
            ++i;
            if (digit()) return fail("leading 0s not permitted in numbers");
        } else if (i < str.size() && str[i] >= '1' && str[i] <= '9') {
            do { ++i; } while (digit());
        } else return fail("at least one digit required in number");
        const size_t integer_end = i;
        size_t fractional_digits = 0;
        if (i < str.size() && str[i] == '.') {
            ++i;
            const size_t fractional_begin = i;
            if (!digit()) return fail("at least one digit required in fractional part");
            do { ++i; } while (digit());
            fractional_digits = i - fractional_begin;
        }
        const size_t coefficient_end = i;
        bool exponent_negative = false;
        uint64_t exponent = 0;
        if (i < str.size() && (str[i] == 'e' || str[i] == 'E')) {
            ++i;
            if (i < str.size() && (str[i] == '+' || str[i] == '-')) {
                exponent_negative = str[i] == '-';
                ++i;
            }
            if (!digit()) return fail("at least one digit required in exponent");
            // Saturation avoids overflow, and is well beyond any allocatable digit count.
            const uint64_t cap = std::numeric_limits<uint64_t>::max() / 10;
            do {
                const unsigned d = str[i++] - '0';
                exponent = exponent > (cap - d) / 10 ? cap : exponent * 10 + d;
            } while (digit());
        }

        size_t coefficient_digits = 0, first_nonzero = 0, trailing_zeros = 0;
        bool all_zero = true;
        for (size_t pos = integer_begin; pos < coefficient_end; ++pos) {
            if (str[pos] == '.') continue;
            if (str[pos] != '0') {
                if (all_zero) first_nonzero = coefficient_digits;
                all_zero = false;
                trailing_zeros = 0;
            } else ++trailing_zeros;
            ++coefficient_digits;
        }
        const bool integer = all_zero || (exponent_negative
            ? trailing_zeros >= fractional_digits && exponent <= trailing_zeros - fractional_digits
            : exponent >= fractional_digits || trailing_zeros >= fractional_digits - exponent);

        // Preserve the convenient int representation when it fits exactly.
        if (coefficient_end == integer_end && i == coefficient_end) {
            int value = 0;
            const auto result = std::from_chars(str.data() + start_pos, str.data() + i, value);
            if (result.ec == std::errc()) return Json(value);
        }
        if (all_zero) return Json(negative ? -0.0 : 0.0, true);
        double value = 0;
        const auto result = std::from_chars(str.data() + start_pos, str.data() + i, value,
                                            std::chars_format::general);
        if (result.ec == std::errc::result_out_of_range) {
            // Valid tiny numbers may underflow to zero. Their exact decimal integrality
            // still matters for schema checks. Overflow cannot be represented as JSON.
            const long double scientific_exponent =
                static_cast<long double>(integer_end - integer_begin) - first_nonzero - 1 +
                (exponent_negative ? -static_cast<long double>(exponent) : static_cast<long double>(exponent));
            if (scientific_exponent >= 0) return fail("number exceeds finite double range");
            value = negative ? -0.0 : 0.0;
        } else if (result.ec != std::errc() || result.ptr != str.data() + i || !std::isfinite(value)) {
            return fail("invalid or nonfinite number");
        }
        return Json(value, integer);
    }

    /* expect(str, res)
     *
     * Expect that 'str' starts at the character that was just read. If it does, advance
     * the input and return res. If not, flag an error.
     */
    Json expect(const string &expected, Json res) {
        assert(i != 0);
        i--;
        if (str.compare(i, expected.length(), expected) == 0) {
            i += expected.length();
            return res;
        } else {
            return fail("parse error: expected " + expected + ", got " + str.substr(i, expected.length()));
        }
    }

    /* parse_json()
     *
     * Parse a JSON object.
     */
    Json parse_json(int depth) {
        if (depth > max_depth) {
            return fail("exceeded maximum nesting depth");
        }

        char ch = get_next_token();
        if (failed)
            return Json();

        if (ch == '-' || (ch >= '0' && ch <= '9')) {
            i--;
            return parse_number();
        }

        if (ch == 't')
            return expect("true", true);

        if (ch == 'f')
            return expect("false", false);

        if (ch == 'n')
            return expect("null", Json());

        if (ch == '"')
            return parse_string();

        if (ch == '{') {
            map<string, Json> data;
            ch = get_next_token();
            if (failed) return Json();
            if (ch == '}')
                return data;

            while (1) {
                if (ch != '"')
                    return fail("expected '\"' in object, got " + esc(ch));

                string key = parse_string();
                if (failed)
                    return Json();
                if (data.find(key) != data.end())
                    return fail("duplicate object key: " + key);

                ch = get_next_token();
                if (failed) return Json();
                if (ch != ':')
                    return fail("expected ':' in object, got " + esc(ch));

                data[std::move(key)] = parse_json(depth + 1);
                if (failed)
                    return Json();

                ch = get_next_token();
                if (failed) return Json();
                if (ch == '}')
                    break;
                if (ch != ',')
                    return fail("expected ',' in object, got " + esc(ch));

                ch = get_next_token();
                if (failed) return Json();
            }
            return data;
        }

        if (ch == '[') {
            vector<Json> data;
            ch = get_next_token();
            if (failed) return Json();
            if (ch == ']')
                return data;

            while (1) {
                i--;
                data.push_back(parse_json(depth + 1));
                if (failed)
                    return Json();

                ch = get_next_token();
                if (failed) return Json();
                if (ch == ']')
                    break;
                if (ch != ',')
                    return fail("expected ',' in list, got " + esc(ch));

                ch = get_next_token();
                if (failed) return Json();
                (void)ch;
            }
            return data;
        }

        return fail("expected value, got " + esc(ch));
    }
};

Json Json::parse(const string &in, string &err, JsonParse strategy) {
    err.clear();
    size_t bad_pos;
    if (!valid_utf8(in, bad_pos)) {
        err = "invalid UTF-8 at byte " + std::to_string(bad_pos);
        return Json();
    }
    JsonParser parser { in, 0, err, false, strategy };
    Json result = parser.parse_json(0);

    // Check for any trailing garbage
    parser.consume_garbage();
    if (parser.failed)
        return Json();
    if (parser.i != in.size())
        return parser.fail("unexpected trailing " + esc(in[parser.i]));

    return result;
}

// Documented in json11.hpp
vector<Json> Json::parse_multi(const string &in,
                               std::string::size_type &parser_stop_pos,
                               string &err,
                               JsonParse strategy) {
    err.clear();
    parser_stop_pos = 0;
    size_t bad_pos;
    if (!valid_utf8(in, bad_pos)) {
        err = "invalid UTF-8 at byte " + std::to_string(bad_pos);
        return {};
    }
    JsonParser parser { in, 0, err, false, strategy };
    vector<Json> json_vec;
    parser.consume_garbage();
    if (!parser.failed) parser_stop_pos = parser.i;
    while (parser.i < in.size() && !parser.failed) {
        Json value = parser.parse_json(0);
        if (parser.failed)
            break;
        json_vec.push_back(std::move(value));

        // Check for another object
        parser.consume_garbage();
        if (parser.failed)
            break;
        parser_stop_pos = parser.i;
    }
    return json_vec;
}

/* * * * * * * * * * * * * * * * * * * *
 * Shape-checking
 */

bool Json::has_shape(const shape & types, string & err) const {
    if (!is_object()) {
        err = "expected JSON object, got " + dump();
        return false;
    }

    const auto& obj_items = object_items();
    for (auto & item : types) {
        const auto it = obj_items.find(item.first);
        if (it == obj_items.cend() || it->second.type() != item.second) {
            err = "bad type for " + item.first + " in " + dump();
            return false;
        }
    }

    return true;
}

} // namespace json11
