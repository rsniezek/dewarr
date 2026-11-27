import { useId, useState } from "react";
import { ReleaseDescription, ReleaseMediaInfo } from "./ReleaseContent";
import { useQuery } from "@tanstack/react-query";
import { ExternalLink } from "lucide-react";
import { api, result } from "../api/client";
import type { components } from "../api/schema";
import SourceReleaseDownload from "./SourceReleaseDownload";
import { transferSize } from "../pages/DownloadConstraints";
import BookDialog from "./BookDialog";
import {
  editionLabel,
  editionResolution,
  matchBasisLabel,
  queryKeyLabel,
} from "../sourceEvidence";

type Item = components["schemas"]["BookSearchView"]["items"][number];
export function ReleaseTags({ release }: { release: Item["release"] }) {
  const edition =
    release.source === "chomikuj" ? editionResolution(release.details) : null;
  const confirmedEdition =
    edition?.confidence === "corroborated" &&
    (edition.release_match === "title" ||
      edition.release_match === "isbn" ||
      edition.release_match === "asin")
      ? edition
      : null;
  return (
    <span className="release-tags">
      {release.source === "mam" &&
        (release.freeleech || release.personal_freeleech) && (
          <span className="release-tag freeleech">Freeleech</span>
        )}
      {release.source === "mam" && release.vip && (
        <span className="release-tag vip">VIP</span>
      )}
      {confirmedEdition && (
        <span
          className="release-tag edition"
          title={`Polish edition ${editionLabel(confirmedEdition)}`}
        >
          PL edition
        </span>
      )}
      {release.source === "chomikuj" &&
        release.details?.single_file === true && (
          <span
            className="release-tag"
            title="Only this matching file is downloaded"
          >
            Single file
          </span>
        )}
    </span>
  );
}
export default function SourceReleaseDetails({
  item,
  searchId,
  rank,
  close,
  disabled,
  canAcquire,
  reviewContext,
}: {
  item: Item;
  searchId: string;
  rank: number;
  close: () => void;
  disabled: boolean;
  canAcquire: boolean;
  reviewContext?: string;
}) {
  const [tab, setTab] = useState("Description");
  const tabsId = useId();
  const original = item.release;
  const folderSourceId =
    typeof original.details?.folder_source_id === "string"
      ? original.details.folder_source_id
      : "";
  const detail = useQuery({
    queryKey: ["mam-release", original.source_id],
    enabled: original.source === "mam" && item.current_connection,
    queryFn: async () =>
      result(
        await api.GET("/api/sources/mam/releases/{source_id}", {
          params: { path: { source_id: original.source_id } },
        }),
      ),
    staleTime: 60_000,
    retry: false,
  });
  const folderUrl = useQuery({
    queryKey: [
      "chomikuj-folder-url",
      searchId,
      item.id,
      folderSourceId || original.source_id,
    ],
    enabled:
      original.source === "chomikuj" &&
      (original.source_id.startsWith("folder:") || Boolean(folderSourceId)) &&
      Boolean(original.folder_id),
    queryFn: async () =>
      result(
        await api.GET(
          "/api/source-searches/{search_id}/results/{result_id}/folder-url",
          {
            params: {
              path: { search_id: searchId, result_id: item.id },
            },
          },
        ),
      ),
    staleTime: 5 * 60_000,
    retry: false,
  });
  const release = detail.data || original;
  const mam = release.source === "mam" ? release : null;
  const chomikuj = release.source === "chomikuj" ? release : null;
  const chomikujFiles = chomikuj?.files ?? [];
  const chomikujWebUrl =
    typeof chomikuj?.details?.web_url === "string"
      ? chomikuj.details.web_url
      : "";
  const chomikujUploader =
    typeof chomikuj?.details?.account_name === "string"
      ? chomikuj.details.account_name
      : "";
  const chomikujFolderUrl = folderUrl.data?.web_url || "";
  const chomikujPath = folderUrl.data?.path?.join(" / ") || "";
  // "Media info" is MAM metadata; chomikuj folders have no such block, and an
  // always-empty tab made the dialog look broken. Show the file list instead.
  const tabs = ["Description", ...(mam ? ["Media info"] : []), "Details"];
  const activeTab = tabs.includes(tab) ? tab : tabs[0];
  const edition =
    release.source === "chomikuj" ? editionResolution(release.details) : null;
  const authorBasis =
    release.details?.author_basis === "release_title"
      ? "from release name"
      : release.details?.author_basis === "edition_resolution"
        ? "from the resolved Polish edition"
        : "";
  return (
    <BookDialog
      title="Release details"
      close={close}
      className="release-dialog"
    >
      <article className="release-detail">
        <div className="release-detail-title">
          <span className="eyebrow">
            {release.source === "mam"
              ? "MAM"
              : release.source === "chomikuj"
                ? "CHOMIKUJ.PL"
                : release.source}{" "}
            · Rank {rank + 1}
          </span>
          <ReleaseTags release={release} />
        </div>
        <h2>{release.title}</h2>
        <p className="muted">
          {release.authors?.join(", ") || "Author not supplied"}
          {release.authors?.length && authorBasis ? ` · ${authorBasis}` : ""}
        </p>
        {edition && (
          <p className="muted release-edition">
            {edition.confidence === "corroborated" &&
            (edition.release_match === "title" ||
              edition.release_match === "isbn" ||
              edition.release_match === "asin")
              ? "Polish edition"
              : "Possible Polish edition"}{" "}
            {editionLabel(edition)}
            {edition.matched_by
              ? ` · matched by ${matchBasisLabel(edition.matched_by)}`
              : ""}
            {edition.confidence ? ` · ${edition.confidence}` : ""}
          </p>
        )}
        <dl className="release-decision-facts">
          <div>
            <dt>Format</dt>
            <dd>{release.formats?.join(", ").toUpperCase() || "Unknown"}</dd>
          </div>
          <div>
            <dt>Size</dt>
            <dd>
              {release.size_bytes == null
                ? "Unknown"
                : transferSize(release.size_bytes)}
            </dd>
          </div>
          <div>
            <dt>Availability</dt>
            <dd>
              {release.protocol === "soulseek"
                ? "Peer online"
                : release.protocol === "direct"
                  ? "Direct download"
                  : `${release.seeders ?? "Unknown"} seeders`}
            </dd>
          </div>
          <div>
            <dt>Narrator</dt>
            <dd>{release.narrators?.join(", ") || "Not supplied"}</dd>
          </div>
        </dl>
        {!!item.assessment.blocked.length && (
          <p className="notice error">{item.assessment.blocked.join(" · ")}</p>
        )}
        {!!item.assessment.explanation.length && (
          <div className="release-explanation">
            <h3>Match evidence</h3>
            <ul>
              {item.assessment.explanation.map((message) => (
                <li key={message}>{message}</li>
              ))}
            </ul>
          </div>
        )}
        <div className="release-detail-actions">
          {canAcquire && (
            <SourceReleaseDownload
              possibleCollection={item.possible_collection}
              reviewContext={reviewContext}
              searchId={searchId}
              resultId={item.id}
              title={release.title}
              disabled={disabled}
              download={item.download}
              showLabel
              offerWedge={
                original.source === "mam" &&
                !original.freeleech &&
                !original.personal_freeleech
              }
            />
          )}
          {mam && (
            <a
              href={`https://www.myanonamouse.net/t/${encodeURIComponent(mam.source_id)}`}
              target="_blank"
              rel="noreferrer"
            >
              View on MAM <ExternalLink size={14} />
            </a>
          )}
          {chomikuj && chomikujFolderUrl ? (
            <a href={chomikujFolderUrl} target="_blank" rel="noreferrer">
              Open folder on chomikuj.pl <ExternalLink size={14} />
            </a>
          ) : chomikuj && chomikujWebUrl ? (
            <a href={chomikujWebUrl} target="_blank" rel="noreferrer">
              Open uploader on chomikuj.pl <ExternalLink size={14} />
            </a>
          ) : null}
        </div>
        {detail.isFetching && (
          <p className="muted" role="status">
            Loading full source details…
          </p>
        )}
        {detail.error && (
          <p className="notice">
            Could not refresh MAM details. Showing the saved search result.{" "}
            <button onClick={() => detail.refetch()}>Retry details</button>
          </p>
        )}
        {mam && !!mam.tags?.length && (
          <div className="release-tags">
            {mam.tags!.map((tag) => (
              <span className="release-tag" key={tag}>
                {tag}
              </span>
            ))}
          </div>
        )}
        <div
          className="release-tabs"
          role="tablist"
          aria-label="Release information"
        >
          {tabs.map((name, index) => (
            <button
              key={name}
              id={`${tabsId}-tab-${index}`}
              role="tab"
              aria-selected={activeTab === name}
              aria-controls={`${tabsId}-panel-${index}`}
              tabIndex={activeTab === name ? 0 : -1}
              onClick={() => setTab(name)}
              onKeyDown={(event) => {
                const next =
                  event.key === "ArrowRight"
                    ? (index + 1) % tabs.length
                    : event.key === "ArrowLeft"
                      ? (index + tabs.length - 1) % tabs.length
                      : event.key === "Home"
                        ? 0
                        : event.key === "End"
                          ? tabs.length - 1
                          : null;
                if (next !== null) {
                  event.preventDefault();
                  setTab(tabs[next]);
                  document.getElementById(`${tabsId}-tab-${next}`)?.focus();
                }
              }}
            >
              {name}
            </button>
          ))}
        </div>
        <section
          className="release-tab-panel"
          role="tabpanel"
          tabIndex={0}
          id={`${tabsId}-panel-${tabs.indexOf(activeTab)}`}
          aria-labelledby={`${tabsId}-tab-${tabs.indexOf(activeTab)}`}
        >
          {activeTab === "Description" && (
            <ReleaseDescription text={release.description} />
          )}
          {activeTab === "Media info" && (
            <ReleaseMediaInfo text={mam?.media_info} />
          )}
          {activeTab === "Details" && (
            <>
              <dl className="release-facts">
                {Object.entries({
                  Format:
                    release.formats?.join(", ").toUpperCase() || "Unknown",
                  Medium:
                    release.medium === "audio"
                      ? "Audiobook"
                      : release.medium === "ebook"
                        ? "Ebook"
                        : "Unknown",
                  Size:
                    release.size_bytes == null
                      ? "Unknown"
                      : transferSize(release.size_bytes),
                  ...(release.protocol === "direct"
                    ? { Availability: "Direct download" }
                    : {
                        Seeds: release.seeders?.toLocaleString() ?? "Unknown",
                      }),
                  Narrators: release.narrators?.join(", ") || "Not supplied",
                  Language: release.language || "Not supplied",
                  ...(edition
                    ? {
                        "Polish title": edition.title || "Not supplied",
                        "Original title":
                          edition.original_title || "Not supplied",
                        "Matched by": edition.matched_by
                          ? matchBasisLabel(edition.matched_by)
                          : "Not supplied",
                        Resolution: edition.confidence || "Not supplied",
                        ...(edition.series
                          ? {
                              Series: `${edition.series}${
                                edition.series_index
                                  ? ` · ${edition.series_index}`
                                  : ""
                              }`,
                            }
                          : {}),
                      }
                    : {}),
                  ...(mam
                    ? {
                        Leechers: mam.leechers?.toLocaleString() ?? "Unknown",
                        "Completed downloads":
                          mam.snatches?.toLocaleString() ?? "Unknown",
                        Uploaded: mam.uploaded_at || "Not supplied",
                        Category: mam.category || "Not supplied",
                        ISBN: mam.isbn || "Not supplied",
                        Series:
                          (mam.series || [])
                            .map(
                              (s) =>
                                `${s.name}${s.position ? ` · ${s.position}` : ""}`,
                            )
                            .join(", ") || "Not supplied",
                      }
                    : {}),
                  ...(item.query_keys?.length
                    ? {
                        "Found by": item.query_keys
                          .map(queryKeyLabel)
                          .join(", "),
                      }
                    : {}),
                  ...(chomikuj
                    ? {
                        Folder: chomikuj.folder_name || "Not supplied",
                        Uploader: chomikujUploader || "Not supplied",
                        "Source ID": chomikuj.source_id,
                        ...(chomikujPath ? { Path: chomikujPath } : {}),
                        Files: chomikujFiles.length
                          ? `${chomikujFiles.length.toLocaleString()} listed`
                          : "None listed",
                      }
                    : {}),
                }).map(([label, value]) => (
                  <div key={label}>
                    <dt>{label}</dt>
                    <dd>{value}</dd>
                  </div>
                ))}
              </dl>
              {chomikuj && (
                <div className="release-contents">
                  <h3>Contents</h3>
                  {chomikujFiles.length ? (
                    <>
                      <ul className="release-files">
                        {chomikujFiles.slice(0, 100).map((file) => (
                          <li key={file.file_id}>
                            <span>{file.name}</span>
                            <span className="release-file-size">
                              {transferSize(file.size_bytes)}
                            </span>
                          </li>
                        ))}
                      </ul>
                      {chomikujFiles.length > 100 && (
                        <p className="muted">
                          Showing 100 of {chomikujFiles.length.toLocaleString()}{" "}
                          listed files.
                        </p>
                      )}
                      <p className="muted">
                        {chomikuj.details?.single_file === true
                          ? "Only the matching file listed here is downloaded; the folder may contain more."
                          : "Only the matching files listed here are downloaded; the folder may contain more."}
                      </p>
                      {!chomikuj.size_exact && (
                        <p className="muted">
                          Search listing sizes are KB-rounded; the exact file
                          list and sizes are fetched before download.
                        </p>
                      )}
                    </>
                  ) : (
                    <p className="muted">The source did not list any files.</p>
                  )}
                </div>
              )}
            </>
          )}
        </section>
        {item.assessment.blocked.map((message) => (
          <p className="notice error" key={message}>
            {message}
          </p>
        ))}
        {!item.current_connection && (
          <p className="notice">
            This result expired or its source changed. Refresh the search.
          </p>
        )}
        {item.assessment.review.map((message) => (
          <p className="notice" key={message}>
            {message}
          </p>
        ))}
      </article>
    </BookDialog>
  );
}
