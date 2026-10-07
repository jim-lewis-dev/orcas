// Strict syntax, Unicode and exact decimal integrality regressions for json11.
#include <cmath>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
#include <vector>
#include "json11.hpp"

using json11::Json;
static int checks = 0;

static void require(bool condition, const std::string &message) {
    ++checks;
    if (!condition) throw std::runtime_error(message);
}

static Json parse(const std::string &text, json11::JsonParse mode = json11::STANDARD) {
    std::string error = "old error";
    const auto value = Json::parse(text, error, mode);
    require(error.empty(), "valid JSON rejected: " + error);
    return value;
}

static void reject(const std::string &text, json11::JsonParse mode = json11::STANDARD) {
    std::string error;
    const auto value = Json::parse(text, error, mode);
    require(!error.empty(), "invalid JSON accepted");
    require(value.is_null(), "failed parse returned a partial value");
}

int main() {
    try {
        const auto object = parse(R"({"a":[null,true,false,-3,1.25],"b":{"a":2},"text":"\"\\\/\b\f\n\r\t\u0000"})");
        require(object["a"].array_items().size() == 5, "valid array changed");
        require(object["text"].string_value().back() == '\0', "escaped NUL lost");
        require(parse(object.dump()) == object, "valid JSON did not round trip");
        require(parse("null").is_null(), "valid null rejected");

        for (const std::string text : {
                R"({"a":1,"a":2})", R"({"a":1,"\u0061":2})",
                R"({"/":1,"\/":2})", R"({"\uD83D\uDE00":1,"😀":2})",
                R"({"\u0000":1,"\u0000":2})", R"({"nested":{"x":1,"x":1}})"}) reject(text);
        require(parse(R"({"a":1,"nested":{"a":2}})")["nested"]["a"].int_value() == 2,
                "keys in different objects treated as duplicates");

        for (const std::string text : {
                "", " ", "-", "+1", "01", "-01", ".1", "1.", "1e", "1e+", "1e-",
                "NaN", "Infinity", "-Infinity", "true false", "nullx", "[1,]", "{\"a\":1,}",
                "[", "{", "{\"a\"", "{\"a\":", "[0", "[0,", "[0]x", "{\"a\" 1}",
                R"("\x")", R"("\u000g")", "\"raw\nnewline\""}) reject(text);
        for (const std::string text : {
                "1e309", "-1e309", "1.7976931348623159e308", "1e99999999999999999999999999"}) reject(text);

        for (const std::string text : {
                "0", "-0", "1", "-1", "1.0", "1e0", "10e-1", "1000e-3", "1.2300e2",
                "0.00100e3", "0.0000", "-0.0e-99999999999999999999999", "0e99999999999999999999",
                "2147483647", "-2147483648", "9007199254740993", "1e308"})
            require(parse(text).is_integer(), "exact integral spelling rejected: " + text);
        for (const std::string text : {
                "0.5", "-0.5", "1000e-4", "1.2300e1", "0.00100e2", "1e-400", "-1e-9999",
                "1.0000000000000001", "2.99999999999999999999", "2147483647.000000000000001"})
            require(!parse(text).is_integer(), "fraction became integral after double rounding: " + text);
        require(parse("1.0000000000000001").number_value() == 1.0, "regression no longer exercises rounding");
        require(parse("1e-400").number_value() == 0.0, "valid underflow not represented as zero");
        require(std::signbit(parse("-1e-9999").number_value()), "negative underflow sign lost");
        require(parse("5e-324").number_value() > 0.0, "smallest subnormal rejected");
        require(std::isfinite(parse("1.7976931348623157e308").number_value()), "largest finite double rejected");
        require(Json(1).is_integer() && Json(-2.0).is_integer() && Json(-0.0).is_integer(), "constructor integrality failed");
        require(!Json(1.25).is_integer() && !Json(true).is_integer() && !Json("1").is_integer() && !Json().is_integer(),
                "nonnumeric or fractional constructor marked integral");
        require(!Json(std::numeric_limits<double>::infinity()).is_integer() &&
                !Json(std::numeric_limits<double>::quiet_NaN()).is_integer(), "nonfinite constructor marked integral");
        require(Json(1e100).int_value() == 0 && Json(std::numeric_limits<double>::quiet_NaN()).int_value() == 0,
                "unsafe floating-to-int conversion");

        for (const std::string text : {
                R"("\uD800")", R"("\uDC00")", R"("\uD800x")", R"("\uD800\n")",
                R"("\uD800\u0041")", R"("\uD800\uD800")", R"("\uDC00\uD800")"}) reject(text);
        require(parse(R"("\uD83D\uDE00")").string_value() == "😀", "valid surrogate pair changed");
        require(parse(R"("\uD800\uDC00")").string_value() == "\xf0\x90\x80\x80", "lowest surrogate pair changed");
        require(parse(R"("\uDBFF\uDFFF")").string_value() == "\xf4\x8f\xbf\xbf", "highest surrogate pair changed");
        require(parse("\"é€😀\"").string_value() == "é€😀", "valid raw UTF-8 changed");
        for (const std::string bytes : {
                "\x80", "\xc0\x80", "\xc1\xbf", "\xc2", "\xc2\x20", "\xe0\x80\x80", "\xe2\x82",
                "\xed\xa0\x80", "\xf0\x80\x80\x80", "\xf4\x90\x80\x80", "\xf5\x80\x80\x80", "\xff"}) {
            reject("\"" + bytes + "\"");
            reject("/*" + bytes + "*/0", json11::COMMENTS);
        }
        // Serializer lookahead must remain in bounds even for programmatic byte strings.
        require(!Json(std::string("\xe2", 1)).dump().empty(), "truncated byte string dump failed");

        const std::vector<std::string> complete = {
            R"({"a":[true,false,null,1.2e-3],"b":"\uD83D\uDE00"})",
            R"([{"escaped":"a\\b\"c\u0000"}])", "[[]]", R"("\uD800\uDC00")"};
        for (const auto &text : complete) {
            parse(text);
            for (size_t length = 0; length < text.size(); ++length) reject(text.substr(0, length));
        }
        std::string deep(201, '[');
        reject(deep + "0" + std::string(201, ']'));

        const std::string commented = "// é\n/* before */ {\"x\": /* between */ [1,2]} /* after */ // eof";
        require(parse(commented, json11::COMMENTS)["x"].array_items().size() == 2, "COMMENTS mode changed");
        reject(commented);
        for (const std::string text : {"/", "/*", "/**", "/* x", "0 /*", "[1,/*", "0 /x"})
            reject(text, json11::COMMENTS);
        std::string error = "old error";
        std::string::size_type stop = 99;
        const std::string multi_text = " /* hi */ 1 true {} // eof";
        const auto multi = Json::parse_multi(multi_text, stop, error, json11::COMMENTS);
        require(error.empty() && multi.size() == 3 && stop == multi_text.size(), "valid parse_multi failed");
        const auto partial = Json::parse_multi("[1] {", stop, error);
        require(!error.empty() && partial.size() == 1 && partial[0].is_array(), "parse_multi exposed failed partial value");
        require(Json::parse_multi(" \n", error).empty() && error.empty(), "empty parse_multi retained old error");
        std::cout << checks << " JSON checks passed\n";
        return 0;
    } catch (const std::exception &error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
