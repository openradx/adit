"use strict";

// The library follows dicognito, which also pseudonymizes the data on the server. Here is what
// ADIT does differently. Keep it in sync with adit/core/utils/pseudonymizer.py.

const PATIENT_BIRTH_DATE = "00100030";
const PATIENT_BIRTH_TIME = "00100032";

// The elements of a content item in a structured report
const CONCEPT_NAME_CODE_SEQUENCE = "0040A043";
const CODE_VALUE = "00080100";
const CODING_SCHEME_DESIGNATOR = "00080102";
const CONTENT_DATE_TIME = "0040A120";
const CONTENT_DATE = "0040A121";
const CONTENT_TIME = "0040A122";
const CONTENT_TEXT = "0040A160";

/**
 * Create the anonymizer for all files of an upload.
 * @param {string} seed
 * @param {{
 *   kept_tags: string[],
 *   removed_tags: string[],
 *   kept_private_tags: {creator: string, group: string, offsets: string[]}[],
 * }} rules The lists from get_anonymizer_rules() of the server
 */
function createUploadAnonymizer(seed, rules) {
  // Without a seed the anonymizer would silently use a random one
  if (!seed) {
    throw new Error("Anonymizer seed must not be empty");
  }

  const anonymizer = new Anonymizer({ seed, protectedTags: rules.kept_tags });

  anonymizer.addElementHandler((dataset, tag) =>
    pseudonymizeBirthDate(dataset, tag, seed)
  );

  anonymizer.addElementHandler((dataset, tag) => {
    if (!rules.removed_tags.includes(tag)) {
      return false;
    }
    delete dataset[tag];
    return true;
  });

  anonymizer.addElementHandler((dataset, tag) => {
    if (!isPrivateTag(tag)) {
      return false;
    }
    if (!isKeptPrivateTag(dataset, tag, rules.kept_private_tags)) {
      delete dataset[tag];
    }
    return true;
  });

  return anonymizer;
}

/**
 * Shift the birth date independently of all other dates.
 *
 * The library shifts all dates by one offset. As some dates are kept, it can be calculated from a
 * shifted date of the same day. The offset of the birth date is therefore derived from the seed
 * and the birth date itself.
 */
async function pseudonymizeBirthDate(dataset, tag, seed) {
  if (tag === PATIENT_BIRTH_DATE) {
    await shiftBirthDate(dataset, tag, PATIENT_BIRTH_TIME, seed);
    return true;
  }

  const isDate = tag === CONTENT_DATE || tag === CONTENT_DATE_TIME;
  if ((!isDate && tag !== CONTENT_TEXT) || !isBirthDateItem(dataset)) {
    return false;
  }

  if (isDate) {
    await shiftBirthDate(dataset, tag, CONTENT_TIME, seed);
  } else {
    // The format is unknown, but the element must not be empty
    dataset[tag].Value = ["REMOVED"];
  }
  return true;
}

async function shiftBirthDate(dataset, dateTag, timeTag, seed) {
  // Old images may have the format YYYY.MM.DD
  const birthDate = String(dataset[dateTag].Value[0] ?? "")
    .replaceAll(".", "")
    .slice(0, 8);

  // The library derives its offset from the seed. It also shifts the time that belongs to a date.
  const birthDateAnonymizer = new Anonymizer({
    seed: `${seed}birth_date_offset${birthDate}`,
  });
  const birthDateOnly = new dcmjs.data.DicomDict({});
  birthDateOnly.dict[dateTag] = dataset[dateTag];
  if (timeTag in dataset) {
    birthDateOnly.dict[timeTag] = dataset[timeTag];
  }
  await birthDateAnonymizer.anonymize(birthDateOnly);
}

// Whether the content item of a structured report has the concept (DCM, 121031) "Subject Birth
// Date". Such an item can't be removed, as others may refer to it by its position.
function isBirthDateItem(dataset) {
  const concepts = dataset[CONCEPT_NAME_CODE_SEQUENCE]?.Value ?? [];
  return concepts.some(
    (concept) =>
      concept[CODING_SCHEME_DESIGNATOR]?.Value?.[0] === "DCM" &&
      concept[CODE_VALUE]?.Value?.[0] === "121031"
  );
}

function isPrivateTag(tag) {
  return parseInt(tag.slice(0, 4), 16) % 2 === 1;
}

function isKeptPrivateTag(dataset, tag, keptPrivateTags) {
  const group = tag.slice(0, 4);
  // The element gggg00bb reserves the elements ggggbb00 to ggggbbFF for its creator
  const isCreator = /^00[1-9A-F][0-9A-F]$/.test(tag.slice(4));
  const creatorTag = isCreator ? tag : `${group}00${tag.slice(4, 6)}`;
  // Compare regardless of case and of the number of spaces inside the name
  const creator = (dataset[creatorTag]?.Value ?? [])
    .join("\\")
    .toUpperCase()
    .trim()
    .split(/\s+/)
    .join(" ");

  return keptPrivateTags.some(
    (kept) =>
      kept.creator === creator &&
      kept.group === group &&
      (isCreator || kept.offsets.includes(tag.slice(6)))
  );
}
