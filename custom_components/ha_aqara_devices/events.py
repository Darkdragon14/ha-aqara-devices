from .sensors import A100_PRO_DOOR_EVENT


# The sensor remains pollable and does not require an occurrence token.
LOCK_DOOR_EVENT = {
    **A100_PRO_DOOR_EVENT,
    "inApp": "door_event_occurrence",
    "key": A100_PRO_DOOR_EVENT["inApp"],
    "event_occurrence": True,
}


G410_FACE_RECOGNITION_EVENT = {
    "name": "Face Recognition",
    "translation_key": "face_recognition_event",
    "icon": "mdi:face-recognition",
    "inApp": "face_recognition",
    "key": "detect_face_event",
    "api": "13.95.85",
    "event_type": "recognized",
}


G410_EVENTS_DEF = [G410_FACE_RECOGNITION_EVENT]
