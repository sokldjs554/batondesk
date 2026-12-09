// 음성 채널: 브라우저의 음성 인식(말하기)과 음성 합성(답 읽어 주기)을 채팅 입력창에 붙인다.
// 서버는 음성을 받지 않는다. 글자로 바뀐 말만 입력창에 채워지고, 보내기는 사람이 누른다.
// 브라우저가 지원하지 않으면 해당 버튼을 숨긴다. 지원 여부는 브라우저마다 다르다(docs/limitations.md).

const STORAGE_KEY = "bd.voice.speak";

const ERROR_TEXT = {
  "not-allowed": "마이크 사용이 막혀 있습니다. 브라우저 주소창의 마이크 권한을 허용해 주세요.",
  "service-not-allowed": "이 브라우저는 음성 인식을 허용하지 않습니다.",
  "no-speech": "소리가 들리지 않았습니다. 다시 눌러 말해 주세요.",
  "audio-capture": "마이크를 찾지 못했습니다.",
  network: "음성 인식 서비스에 연결하지 못했습니다. 글자로 입력해 주세요.",
  "language-not-supported": "이 브라우저는 한국어 음성 인식을 지원하지 않습니다.",
};

/** 입력칸에 이미 있던 글 뒤에 말한 글을 붙인다(앞뒤 공백을 하나로). */
export function mergeSpoken(base, spoken) {
  const head = String(base || "").replace(/\s+$/, "");
  const tail = String(spoken || "").trim();
  if (!tail) return head;
  return head ? `${head} ${tail}` : tail;
}

export function recognitionErrorText(code) {
  return ERROR_TEXT[code] || "음성 인식을 하지 못했습니다. 글자로 입력해 주세요.";
}

function readPreference() {
  try {
    return localStorage.getItem(STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

function writePreference(on) {
  try {
    localStorage.setItem(STORAGE_KEY, on ? "1" : "0");
  } catch {
    /* 저장하지 못해도 이번 화면에서는 동작한다 */
  }
}

/**
 * @param {{ input: HTMLTextAreaElement, mic: HTMLButtonElement, speakToggle: HTMLButtonElement, row: HTMLElement,
 *           onChange: () => void, notify: (text: string) => void }} ui
 */
export function setupVoice(ui) {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition || null;
  const synth = "speechSynthesis" in window && typeof window.SpeechSynthesisUtterance === "function" ? window.speechSynthesis : null;
  const api = { supported: Boolean(Recognition || synth), speakReply, stop: stopAll, listening: () => listening };
  let recognition = null;
  let listening = false;
  let speakOn = Boolean(synth) && readPreference();

  ui.mic.classList.toggle("hidden", !Recognition);
  ui.speakToggle.classList.toggle("hidden", !synth);
  ui.row.classList.toggle("hidden", !api.supported);
  if (!api.supported) return api;
  paintSpeak();

  function paintMic() {
    ui.mic.setAttribute("aria-pressed", String(listening));
    ui.mic.textContent = listening ? "듣는 중… (눌러서 멈춤)" : "말하기";
    ui.mic.classList.toggle("btn-coral", listening);
  }

  function paintSpeak() {
    ui.speakToggle.setAttribute("aria-pressed", String(speakOn));
    ui.speakToggle.textContent = speakOn ? "답 읽어 주기: 켜짐" : "답 읽어 주기: 꺼짐";
  }

  function stopSpeaking() {
    if (synth) synth.cancel();
  }

  function stopListening() {
    if (recognition) {
      try {
        recognition.stop();
      } catch {
        /* 이미 멈춘 경우 */
      }
    }
  }

  function stopAll() {
    stopSpeaking();
    stopListening();
  }

  function speakReply(text) {
    if (!synth || !speakOn) return;
    const clean = String(text || "").replace(/\s+/g, " ").trim();
    if (!clean) return;
    stopSpeaking();
    const utterance = new window.SpeechSynthesisUtterance(clean);
    utterance.lang = "ko-KR";
    synth.speak(utterance);
  }

  ui.speakToggle.addEventListener("click", () => {
    speakOn = !speakOn;
    writePreference(speakOn);
    if (!speakOn) stopSpeaking();
    paintSpeak();
  });

  if (Recognition) {
    ui.mic.addEventListener("click", () => {
      if (listening) {
        stopListening();
        return;
      }
      stopSpeaking(); // 읽어 주는 소리를 마이크가 다시 듣지 않게
      const base = ui.input.value;
      recognition = new Recognition();
      recognition.lang = "ko-KR";
      recognition.interimResults = true;
      recognition.continuous = false;
      recognition.maxAlternatives = 1;
      recognition.onstart = () => {
        listening = true;
        ui.notify("");
        paintMic();
      };
      recognition.onresult = (event) => {
        let spoken = "";
        for (let i = 0; i < event.results.length; i += 1) spoken += event.results[i][0].transcript;
        ui.input.value = mergeSpoken(base, spoken);
        ui.onChange();
      };
      recognition.onerror = (event) => ui.notify(recognitionErrorText(event.error));
      recognition.onend = () => {
        listening = false;
        paintMic();
        ui.input.focus();
      };
      try {
        recognition.start();
      } catch {
        ui.notify(recognitionErrorText(""));
      }
    });
    paintMic();
  }
  return api;
}
