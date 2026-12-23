import React from 'react';
import { useYoutubeMusicLinkingSection } from '../../hooks/useYoutubeMusicLinkingSection';
import { SearchInput } from '../ui/SearchInput';
import { PaginationBar } from '../ui/PaginationBar';

type Candidate = {
  channelId: string;
  name: string;
  shared: number;
  spotifyShared: number;
  coverage: number;
  sampleTitles: string[];
  heldByArtistId?: number | null;
};

function CandidateList({
  artistId,
  candidates,
  onLink,
}: {
  artistId: number;
  candidates: Candidate[];
  onLink: (artistId: number, channelId: string) => void;
}) {
  if (candidates.length === 0) {
    return (
      <span className='text-sm text-gray-500 dark:text-slate-400'>
        No same-name channel found yet
      </span>
    );
  }
  return (
    <ul className='space-y-2'>
      {candidates.map(c => (
        <li key={c.channelId} className='flex items-start gap-3'>
          <button
            onClick={() => onLink(artistId, c.channelId)}
            disabled={c.heldByArtistId != null}
            className='px-2 py-1 text-xs font-medium rounded bg-indigo-600 text-white hover:bg-indigo-700 disabled:opacity-40 disabled:cursor-not-allowed'
            title={
              c.heldByArtistId != null
                ? `Already linked to artist #${c.heldByArtistId}`
                : 'Link this channel'
            }
          >
            Link
          </button>
          <div className='text-sm'>
            <a
              href={`https://music.youtube.com/channel/${c.channelId}`}
              target='_blank'
              rel='noreferrer'
              className='font-medium text-indigo-600 dark:text-indigo-400 hover:underline'
            >
              {c.name}
            </a>
            <span className='ml-2 text-gray-500 dark:text-slate-400'>
              {c.shared > 0
                ? `${c.shared} shared release${c.shared !== 1 ? 's' : ''} (${Math.round(c.coverage * 100)}%)`
                : 'no shared releases: check it is the right artist'}
              {c.spotifyShared > 0 &&
                ` · ${c.spotifyShared} from your Spotify artist`}
            </span>
            {c.sampleTitles.length > 0 && (
              <div className='text-xs text-gray-500 dark:text-slate-400'>
                e.g. {c.sampleTitles.join(', ')}
              </div>
            )}
          </div>
        </li>
      ))}
    </ul>
  );
}

export function YoutubeMusicLinkingSection() {
  const {
    artists,
    totalCount,
    totalPages,
    loading,
    error,
    page,
    setPage,
    pageSize,
    searchTerm,
    handleSearchChange,
    handleLink,
  } = useYoutubeMusicLinkingSection();

  return (
    <div className='space-y-4'>
      <div className='p-4 bg-amber-50 dark:bg-amber-950 border border-amber-200 dark:border-amber-800 rounded-lg text-sm text-amber-800 dark:text-amber-300'>
        These tracked artists are not linked to YouTube Music, so they can only
        be checked for new releases while Deezer&apos;s API lasts (until January
        2027). Links are retried weekly; pick a channel below where the evidence
        was not conclusive.
      </div>

      <div className='flex items-center gap-4 flex-wrap'>
        <SearchInput
          placeholder='Search unlinked artists...'
          onSearch={handleSearchChange}
          initialValue={searchTerm}
          className='w-64'
        />
        <span className='text-sm text-gray-500 dark:text-slate-400'>
          {totalCount} unlinked artist{totalCount !== 1 ? 's' : ''}
        </span>
      </div>

      {error && (
        <div className='p-4 bg-red-50 dark:bg-red-950 border border-red-200 rounded-lg text-red-700 dark:text-red-400'>
          Error loading artists: {error.message}
        </div>
      )}

      <div className='bg-white dark:bg-slate-800 rounded shadow overflow-hidden'>
        <div className='overflow-x-auto'>
          <table className='min-w-full divide-y divide-gray-200 dark:divide-slate-700'>
            <thead className='bg-gray-50 dark:bg-slate-900'>
              <tr>
                <th className='px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-slate-400 uppercase tracking-wider'>
                  Artist
                </th>
                <th className='px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-slate-400 uppercase tracking-wider'>
                  Songs
                </th>
                <th className='px-6 py-3 text-left text-xs font-medium text-gray-500 dark:text-slate-400 uppercase tracking-wider'>
                  YouTube Music candidates
                </th>
              </tr>
            </thead>
            <tbody className='bg-white dark:bg-slate-800 divide-y divide-gray-200 dark:divide-slate-700'>
              {artists.map(artist => (
                <tr key={artist.id}>
                  <td className='px-6 py-4 align-top'>
                    <div className='font-medium text-gray-900 dark:text-slate-100'>
                      {artist.name}
                    </div>
                    {artist.trackingTier >= 2 && (
                      <span className='text-xs text-amber-600 dark:text-amber-400'>
                        Favourite
                      </span>
                    )}
                  </td>
                  <td className='px-6 py-4 align-top text-sm text-gray-500 dark:text-slate-400'>
                    {artist.downloadedSongCount}/{artist.songCount}
                  </td>
                  <td className='px-6 py-4'>
                    <CandidateList
                      artistId={artist.id}
                      candidates={artist.ytmusicLinkCandidates}
                      onLink={handleLink}
                    />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {totalPages > 1 && (
          <PaginationBar
            page={page}
            totalPages={totalPages}
            totalCount={totalCount}
            pageSize={pageSize}
            onPageChange={setPage}
            loading={loading}
          />
        )}
      </div>

      {!loading && artists.length === 0 && (
        <div className='text-center py-8 text-gray-500 dark:text-slate-400'>
          Every tracked artist is linked to YouTube Music
        </div>
      )}
      {loading && artists.length === 0 && (
        <div className='text-center py-8 text-gray-500 dark:text-slate-400'>
          Loading artists...
        </div>
      )}
    </div>
  );
}
