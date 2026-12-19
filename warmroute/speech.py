"""Amazon Polly: a short spoken alert in Hindi for the two alerts that need someone to act.

- A shelter operator hears "new request" for a request waiting on their shelter.
- A helper who gives rides hears "ride needed" for an open ride offer.

The words come only from the fixed templates below, filled with a number of people,
a rounded distance and the nearest shelter's name. Free-text notes, names, phone
numbers and exact locations are never spoken. Audio is cached by a hash of
(voice, engine, text): in memory, and in S3 under polly-cache/ when ARCHIVE_BUCKET
is set, so the same phrase is synthesised once.

The voice is POLLY_VOICE (default Kajal) with POLLY_ENGINE (default neural). At first
use DescribeVoices(LanguageCode=hi-IN) checks that the voice exists in the region for
that engine and otherwise picks one that does.
"""
from __future__ import annotations

import hashlib
import logging
import threading

from . import awsx

log = logging.getLogger("warmroute.speech")

DEMO_POLLY_PER_HOUR = 40
KINDS = ("operator_request", "transport_offer")

NUM_HI = {1: "एक", 2: "दो", 3: "तीन", 4: "चार", 5: "पाँच", 6: "छह", 7: "सात", 8: "आठ", 9: "नौ", 10: "दस",
          11: "ग्यारह", 12: "बारह", 13: "तेरह", 14: "चौदह", 15: "पंद्रह", 16: "सोलह", 17: "सत्रह", 18: "अठारह",
          19: "उन्नीस", 20: "बीस"}
NUM_EN = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine",
          10: "ten"}


def _num_hi(n: int) -> str:
    return NUM_HI.get(n, str(n))


def people_hi(n: int) -> str:
    return "एक व्यक्ति" if n == 1 else f"{_num_hi(n)} लोग"


def distance_hi(m: int | None) -> str | None:
    """Rounded to the nearest half kilometre, in words."""
    if m is None:
        return None
    half = round(m / 500)
    if half <= 0:
        return "पास में ही"
    whole, has_half = divmod(half, 2)
    if not has_half:
        return f"{_num_hi(whole)} किलोमीटर"
    if whole == 0:
        return "आधा किलोमीटर"
    if whole == 1:
        return "डेढ़ किलोमीटर"
    if whole == 2:
        return "ढाई किलोमीटर"
    return f"साढ़े {_num_hi(whole)} किलोमीटर"


def distance_en(m: int | None) -> str | None:
    if m is None:
        return None
    km = round(m / 500) / 2
    if km <= 0:
        return "close by"
    return f"{km:g} kilometre{'s' if km != 1 else ''}"


def template(kind: str, lang: str, people: int, distance_m: int | None, near: str | None) -> str:
    """The only place spoken words come from. `near` is a shelter name from DUSIB's list, or None."""
    if lang == "en":
        who = f"{NUM_EN.get(people, str(people))} {'person' if people == 1 else 'people'}"
        d = distance_en(distance_m)
        if kind == "operator_request":
            return " ".join(x for x in ["New rescue request.", f"{who.capitalize()}.",
                                        f"Near {near}." if near else None,
                                        f"About {d} from your shelter." if d else None,
                                        "Open WarmRoute to accept or decline."] if x)
        return " ".join(x for x in ["Ride needed.", f"{who.capitalize()} to take to a shelter.",
                                    f"About {d} from you." if d else None,
                                    "Open WarmRoute if you can help."] if x)
    d = distance_hi(distance_m)
    if kind == "operator_request":
        parts = ["नया अनुरोध।", f"{people_hi(people)}।", f"{near} के पास।" if near else None,
                 f"आपके शेल्टर से लगभग {d} दूर।" if d else None, "वॉर्मरूट खोलकर स्वीकार या मना करें।"]
    else:
        parts = ["सवारी चाहिए।", f"{people_hi(people)} को शेल्टर ले जाना है।",
                 f"आपसे लगभग {d} दूर।" if d else None, "मदद कर सकें तो वॉर्मरूट खोलें।"]
    return " ".join(p for p in parts if p)


class Speech:
    def __init__(self, settings):
        self.s = settings
        self._mem: dict[str, bytes] = {}
        self._lock = threading.Lock()
        self._voice: tuple[str, str] | None = None

    def available(self) -> bool:
        return bool(self.s.polly_enabled and awsx.enabled())

    def voice(self) -> tuple[str, str]:
        """(voice id, engine), checked once with DescribeVoices."""
        if self._voice:
            return self._voice
        want, engine = self.s.polly_voice or "Kajal", self.s.polly_engine or "neural"
        try:
            res = awsx.call("polly", "DescribeVoices", lambda c: c.describe_voices(LanguageCode="hi-IN"),
                            note="checked the Hindi voices")
            voices = res.get("Voices") or []
            by_id = {v["Id"]: v for v in voices}
            if want in by_id and engine in (by_id[want].get("SupportedEngines") or [engine]):
                pick = (want, engine)
            else:
                same = [v for v in voices if engine in (v.get("SupportedEngines") or [])]
                any_v = same[0] if same else (voices[0] if voices else None)
                pick = (any_v["Id"], engine if same else (any_v.get("SupportedEngines") or ["standard"])[0]) \
                    if any_v else (want, engine)
            self._voice = pick
        except awsx.AwsUnavailable:
            return want, engine     # try the configured voice; check again next time
        return self._voice

    @staticmethod
    def key(voice: str, engine: str, text: str) -> str:
        return hashlib.sha256(f"{voice}|{engine}|{text}".encode("utf-8")).hexdigest()

    def audio(self, text: str, lang: str = "hi") -> bytes:
        """MP3 bytes for text. Raises awsx.AwsUnavailable when it cannot be had."""
        if not self.available():
            raise awsx.AwsUnavailable("spoken alerts are off", "disabled")
        voice, engine = self.voice()
        k = self.key(voice, engine, text)
        with self._lock:
            hit = self._mem.get(k)
        if hit:
            return hit   # no AWS call: nothing to show in the activity strip
        bucket = self.s.archive_bucket
        if bucket:
            try:
                res = awsx.call("s3", "GetObject", lambda c: c.get_object(Bucket=bucket, Key=f"polly-cache/{k}.mp3"),
                                note="spoken alert from the S3 cache", expected=("NoSuchKey", "404"),
                                expected_note="spoken alert not in the S3 cache yet")
                data = res["Body"].read()
                self._remember(k, data)
                return data
            except awsx.AwsUnavailable:
                pass  # not cached yet (or S3 is down): synthesise
        if self.s.demo_mode and not awsx.allow("polly-demo", DEMO_POLLY_PER_HOUR):
            awsx.skipped("polly", "SynthesizeSpeech", f"demo limit of {DEMO_POLLY_PER_HOUR} an hour reached; beep instead")
            raise awsx.AwsUnavailable("demo hourly limit reached", "Skipped")
        res = awsx.call("polly", "SynthesizeSpeech", lambda c: c.synthesize_speech(
            Text=text, VoiceId=voice, Engine=engine, OutputFormat="mp3", SampleRate="22050",
            LanguageCode="hi-IN" if lang == "hi" else "en-IN"), note=f"spoken alert in {'Hindi' if lang == 'hi' else 'English'}")
        data = res["AudioStream"].read()
        self._remember(k, data)
        if bucket:
            awsx.background(lambda: self._put_cache(bucket, k, data))
        return data

    def _remember(self, k: str, data: bytes) -> None:
        with self._lock:
            if len(self._mem) > 300:
                self._mem.clear()
            self._mem[k] = data

    def clear_cache(self) -> None:
        """Forget the in-memory clips (the demo's Reset, so each run shows its AWS calls)."""
        self._mem.clear()

    @staticmethod
    def _put_cache(bucket, k, data) -> None:
        try:
            awsx.call("s3", "PutObject", lambda c: c.put_object(
                Bucket=bucket, Key=f"polly-cache/{k}.mp3", Body=data, ContentType="audio/mpeg",
                ServerSideEncryption="AES256"), note="spoken alert saved to the S3 cache")
        except awsx.AwsUnavailable:
            pass
