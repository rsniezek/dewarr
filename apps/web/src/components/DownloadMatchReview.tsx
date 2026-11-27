import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError, result } from "../api/client";
import type { components } from "../api/schema";
import { Loading, Notice } from "../components";
import { Link } from "react-router-dom";
import { randomUUID } from "../randomUUID";

type Inspection = components["schemas"]["InspectionView"];
type Plan = components["schemas"]["FrozenPlanView"];
type Candidate = components["schemas"]["MatchCandidate"];

const FILE_EDITION = "file-edition";

function editionLabel(candidate: Candidate) {
  const language = candidate.language
    ? candidate.language.toUpperCase()
    : "Language unknown";
  const narrators = candidate.narrators.length
    ? candidate.narrators.join(", ")
    : "Narrator unknown";
  const year = candidate.year ? String(candidate.year) : "Year unknown";
  const fit =
    candidate.satisfies_request === true
      ? " · matches the request"
      : candidate.satisfies_request === false
        ? " · does not match the request"
        : "";
  return `${language} · ${narrators} · ${year} · ${
    candidate.version_title || candidate.title
  }${fit}`;
}

function candidateBlocked(candidate: Candidate) {
  return candidate.conflicts.some(
    (conflict) =>
      conflict === "Resolve this catalog version's pending metadata conflict" ||
      conflict === "This catalog identity was explicitly rejected",
  );
}

/** A saved download needs a decision about its files, not another catalog workflow. */
export default function DownloadMatchReview({
  inspection,
  retry,
  retrying,
}: {
  inspection: Inspection;
  retry: () => void;
  retrying: boolean;
}) {
  const download = inspection.download!;
  const cache = useQueryClient();
  const [destinationId, setDestinationId] = useState("");
  const [versionId, setVersionId] = useState("");
  const [complete, setComplete] = useState(false);
  const [reviewingFiles, setReviewingFiles] = useState(false);
  const prepared = useRef<{
    plan: Plan;
    destination: { id: string; revision: string };
    key: string;
  } | null>(null);
  const context = useQuery({
    retry: (attempt, error) =>
      attempt < 1 && error instanceof ApiError && error.status === 409,
    queryKey: [
      "download-review-context",
      inspection.id,
      inspection.snapshot?.revision,
    ],
    queryFn: async () => {
      const [grouping, settings, destinations] = await Promise.all([
        api
          .GET("/api/organization/inspections/{inspection_id}/grouping", {
            params: { path: { inspection_id: inspection.id } },
          })
          .then(result),
        api.GET("/api/organization/settings").then(result),
        api.GET("/api/organization/destinations").then(result),
      ]);
      const matches = result(
        await api.GET("/api/organization/inspections/{inspection_id}/matches", {
          params: {
            path: { inspection_id: inspection.id },
            query: { grouping_revision: grouping.revision, limit: 10 },
          },
        }),
      );
      return { grouping, settings, destinations, matches };
    },
  });
  const data = context.data;
  const group =
    data?.grouping.content.groups.length === 1
      ? data.grouping.content.groups[0]
      : undefined;
  const match = data?.matches.items.find(
    (item) => item.group_key === group?.key,
  );
  const request = match?.request;
  const candidates =
    match?.candidates.filter((item) => item.work_id === download.work_id) || [];
  const selectable = candidates.filter((item) => !candidateBlocked(item));
  const identified = selectable.filter((item) => item.identifier_match);
  const compatible = selectable.filter(
    (item) => item.satisfies_request === true,
  );
  const fileEdition = match?.file_edition;
  const fileEditionUsable =
    fileEdition?.satisfies_request === true && compatible.length === 0;
  const candidate =
    versionId === FILE_EDITION
      ? undefined
      : selectable.find((item) => item.version_id === versionId) ||
        selectable.find(
          (item) => item.version_id === match?.selected_version_id,
        ) ||
        (identified.length === 1 ? identified[0] : undefined) ||
        (compatible.length === 1 ? compatible[0] : undefined) ||
        (fileEditionUsable ? undefined : selectable[0]);
  const selectedValue =
    versionId === FILE_EDITION || (!candidate && fileEditionUsable)
      ? FILE_EDITION
      : candidate?.version_id || "";
  const issues = [
    ...(download.file_conflicts || []),
    ...(match?.evidence.issues || []),
  ];
  const conflicts =
    candidate?.conflicts.filter(
      (reason) =>
        !(
          reason === "Embedded title is missing or differs" &&
          !match?.evidence.titles?.length
        ) &&
        !(
          reason === "Embedded authors are missing or differ" &&
          !match?.evidence.authors?.length
        ),
    ) || [];
  const requestMismatch =
    !!request && !!candidate && candidate.satisfies_request === false;
  const requiredLanguage = request?.language?.toLowerCase();
  const autoConflicts =
    !!candidate &&
    match?.selected_version_id === candidate.version_id &&
    conflicts.length > 0;
  const blocked =
    !group ||
    group.medium !== download.medium ||
    !match ||
    match.truncated ||
    identified.length > 1 ||
    autoConflicts ||
    issues.length > 0 ||
    match.candidates.some(
      (item) => item.identifier_match && item.work_id !== download.work_id,
    );
  const unreadable =
    inspection.snapshot?.files.filter(
      (file) =>
        file.state === "held" &&
        (file.medium ||
          /\.(epub|pdf|cbz|m4b|m4a|mp3|flac|ogg|opus|aac|wav|wma)$/i.test(
            file.path,
          )),
    ) || [];
  const reason = unreadable.length
    ? unreadable[0].reason ||
      "The downloaded book could not be read. Check its files and try again."
    : data?.grouping.content.groups.length === 0
      ? "No supported book files were found in this download."
      : !group
        ? "These files may contain several books. Choose a download containing only the requested book."
        : identified.length > 1
          ? "The files point to more than one catalog edition. We need a clearer release to avoid importing the wrong edition."
          : download.file_conflicts?.length
            ? download.file_conflicts[0]
            : issues.length
              ? "Some files could not be verified or contain conflicting information."
              : "The downloaded files do not agree with the book you requested.";
  const destinations =
    data?.destinations.filter(
      (item) =>
        item.medium === download.medium &&
        item.enabled &&
        item.publication_available,
    ) || [];
  const saved = destinations.filter(
    (item) =>
      item.backend_path === download.destination ||
      item.local_path === download.destination,
  );
  const needsDestination =
    destinations.length > 1 && !download.destination_id && saved.length !== 1;
  const destination =
    destinations.find((item) => item.id === destinationId) ||
    (download.destination_id
      ? destinations.find((item) => item.id === download.destination_id)
      : saved.length === 1
        ? saved[0]
        : destinations.length === 1
          ? destinations[0]
          : undefined);
  const confirm = useMutation({
    mutationFn: async () => {
      if (!prepared.current) {
        if (!data || !group || !destination || blocked || !complete)
          throw new Error("Refresh the review before importing.");
        const version =
          candidate?.version_id ||
          result(
            await api.POST(
              "/api/organization/inspections/{inspection_id}/editions",
              {
                params: { path: { inspection_id: inspection.id } },
                body: {
                  work_id: download.work_id,
                  group_key: group.key,
                  grouping_revision: data.grouping.revision,
                },
              },
            ),
          ).version_id;
        const plan = result(
          await api.POST(
            "/api/organization/inspections/{inspection_id}/plans",
            {
              params: { path: { inspection_id: inspection.id } },
              body: {
                inspection_revision: inspection.snapshot!.revision,
                grouping_revision: data.grouping.revision,
                profile_revision: data.settings.revision,
                include_covers: true,
                destinations: { [download.medium]: destination.id },
                selections: [
                  {
                    group_key: group.key,
                    work_id: download.work_id,
                    version_id: version,
                    full_content: true,
                    contents_confirmed: false,
                    ...(match?.status === "matched"
                      ? { match_revision: match.revision }
                      : {}),
                  },
                ],
              },
            },
          ),
        );
        prepared.current = {
          plan,
          destination: { id: destination.id, revision: destination.revision },
          key: randomUUID(),
        };
      }
      const frozen = prepared.current;
      return result(
        await api.POST("/api/organization/plans/{plan_id}/imports", {
          params: {
            path: { plan_id: frozen.plan.id },
            header: { "idempotency-key": frozen.key },
          },
          body: {
            plan_revision: frozen.plan.revision,
            destinations: { [download.medium]: frozen.destination },
          },
        }),
      );
    },
    onSuccess: async () => {
      await Promise.all([
        cache.invalidateQueries({ queryKey: ["inspection", inspection.id] }),
        cache.invalidateQueries({ queryKey: ["requests"] }),
      ]);
    },
  });
  return (
    <section className="download-attention" aria-label="Download next step">
      {context.isPending ? (
        <Loading />
      ) : data ? (
        blocked ? (
          <>
            <h3>This download needs a closer look</h3>
            <p>{reason}</p>
            {!!match?.evidence.titles?.length && (
              <p className="download-file-title">
                <span>Title found in the files</span>
                <strong>{match.evidence.titles.join(" · ")}</strong>
              </p>
            )}
            <div className="actions">
              {!!unreadable.length && download.can_retry && (
                <button className="primary" disabled={retrying} onClick={retry}>
                  {retrying ? "Checking files…" : "Check files again"}
                </button>
              )}
              <Link
                className="button"
                to={`/books/${download.work_id}?tab=sources`}
              >
                Find another download
              </Link>
              <Link to={`/books/${download.work_id}?tab=manage`}>
                Review book metadata
              </Link>
            </div>
          </>
        ) : download.can_retry && !reviewingFiles ? (
          <>
            <h3>Finish checking the download</h3>
            <p role="status">
              {download.message ||
                "Check the completed files again and add them to your library."}
            </p>
            <div className="actions">
              <button className="primary" disabled={retrying} onClick={retry}>
                {retrying ? "Checking download…" : "Continue automatically"}
              </button>
              <button onClick={() => setReviewingFiles(true)}>
                Confirm completeness myself
              </button>
            </div>
          </>
        ) : (
          <>
            <h3>Do these files contain the whole book?</h3>
            <p>
              {download.message ||
                "Automatic checks could not establish whether these files contain the complete book."}
            </p>
            <dl className="import-evidence">
              <div>
                <dt>Inspected files</dt>
                <dd>
                  {group?.files.length || 0}{" "}
                  {download.medium === "audio" ? "audio" : "ebook"} files ·
                  readable files do not establish completeness
                </dd>
              </div>
              <div>
                <dt>Match evidence</dt>
                <dd>
                  {candidate?.reasons?.join(" · ") ||
                    "No catalog edition was confidently identified. Your confirmation will use the inspected file edition."}
                </dd>
              </div>
              <div>
                <dt>Library destination</dt>
                <dd>
                  {destination?.backend_path || "Choose a library folder below"}
                </dd>
              </div>
              <div>
                <dt>File handling</dt>
                <dd>
                  {destination?.mode === "hardlink"
                    ? "The library gets a hardlink: no extra disk space, and the downloaded folder can be removed without losing the library copy."
                    : destination?.mode === "copy"
                      ? "The library gets its own copy; the downloaded folder stays in place."
                      : "The library destination decides how files are stored."}{" "}
                  <Link to="/settings#libraries">Change</Link>
                </dd>
              </div>
            </dl>
            <p>
              Check the file list and recording or edition details before
              confirming that every chapter is included. Missing chapters cannot
              be inferred from a successful file read.
            </p>
            {request && (
              <p className="muted">
                Request: {request.medium === "audio" ? "Audiobook" : "Ebook"}
                {request.language
                  ? ` in ${request.language.toUpperCase()}`
                  : " in any language"}
                .
              </p>
            )}
            {(!!selectable.length || fileEditionUsable) && (
              <label className="download-destination">
                Edition
                <select
                  value={selectedValue}
                  disabled={confirm.isPending || !!prepared.current}
                  onChange={(event) => setVersionId(event.target.value)}
                >
                  {fileEditionUsable && (
                    <option value={FILE_EDITION}>
                      Create from these files ·{" "}
                      {fileEdition?.language?.toUpperCase()} ·{" "}
                      {fileEdition?.title}
                      {fileEdition?.isbn ? ` · ISBN ${fileEdition.isbn}` : ""}
                    </option>
                  )}
                  {selectable.map((item) => (
                    <option key={item.version_id} value={item.version_id}>
                      {editionLabel(item)}
                    </option>
                  ))}
                </select>
              </label>
            )}
            {!!conflicts.length && (
              <p className="muted">Edition notes: {conflicts.join(" · ")}</p>
            )}
            {requestMismatch && (
              <p className="notice">
                This request asks for{" "}
                {request?.language?.toUpperCase() || "a language"}{" "}
                {request?.medium}; the selected edition is{" "}
                {candidate?.language?.toUpperCase() || "unknown language"}.
                Choose an edition marked as matching the request, or find
                another download.
              </p>
            )}
            {!candidate && fileEditionUsable && (
              <p className="muted">
                No catalog edition of this format matches. The linked release
                identifies the {fileEdition?.language?.toUpperCase()}{" "}
                {download.medium === "audio" ? "audiobook" : "ebook"} edition{" "}
                <strong>{fileEdition?.title}</strong>
                {fileEdition?.isbn ? ` (ISBN ${fileEdition.isbn})` : ""};
                confirming will add that edition from these files.
              </p>
            )}
            {!candidate && !fileEditionUsable && (
              <p className="notice">
                No catalog edition was identified, and the files do not
                establish an edition that can be added automatically.
                {requiredLanguage
                  ? ` The request asks for ${requiredLanguage.toUpperCase()}.`
                  : ""}{" "}
                Choose a catalog edition or find another download.
              </p>
            )}
            <label className="download-complete-check">
              <input
                type="checkbox"
                checked={complete}
                disabled={confirm.isPending || !!prepared.current}
                onChange={(event) => setComplete(event.target.checked)}
              />
              <span>These files contain the complete book</span>
            </label>
            {needsDestination && (
              <label className="download-destination">
                Library folder
                <select
                  value={destinationId}
                  onChange={(event) => setDestinationId(event.target.value)}
                >
                  <option value="">Choose a library folder</option>
                  {destinations.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.backend_path}
                    </option>
                  ))}
                </select>
              </label>
            )}
            {(!destinations.length ||
              (download.destination_id && !destination)) && (
              <p>
                Connect a library folder in{" "}
                <Link to="/settings#libraries">Library settings</Link> to
                continue.
              </p>
            )}
            <div className="actions">
              <button
                className="primary"
                disabled={
                  !destination ||
                  !complete ||
                  confirm.isPending ||
                  requestMismatch ||
                  (!candidate && !fileEditionUsable)
                }
                onClick={() => confirm.mutate()}
              >
                {confirm.isPending
                  ? "Adding to library…"
                  : prepared.current
                    ? "Retry import"
                    : "Add to library"}
              </button>
              <Link to={`/books/${download.work_id}?tab=sources`}>
                Find another download
              </Link>
            </div>
          </>
        )
      ) : null}
      <Notice error={context.error || confirm.error} />
      {context.isError && (
        <button
          disabled={context.isFetching}
          onClick={() => void context.refetch()}
        >
          {context.isFetching ? "Refreshing…" : "Refresh review"}
        </button>
      )}
    </section>
  );
}
