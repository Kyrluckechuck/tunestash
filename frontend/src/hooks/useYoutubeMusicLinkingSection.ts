import { useState, useMemo, useCallback } from 'react';
import { useQuery, useMutation } from '@apollo/client/react';
import {
  GetUnlinkedArtistsDocument,
  LinkArtistToYoutubeMusicDocument,
} from '../types/generated/graphql';
import { useDebouncedSearch } from './useDebouncedSearch';
import { useToast } from '../components/ui/useToast';

const PAGE_SIZE = 50;

export function useYoutubeMusicLinkingSection() {
  const [searchQuery, setSearchQuery] = useState('');
  const [page, setPage] = useState(1);
  const { debouncedTerm, handleSearchChange, searchTerm } =
    useDebouncedSearch(setSearchQuery);
  const toast = useToast();

  const variables = useMemo(
    () => ({ page, pageSize: PAGE_SIZE, search: debouncedTerm || undefined }),
    [page, debouncedTerm]
  );

  const { data, loading, error } = useQuery(GetUnlinkedArtistsDocument, {
    variables,
  });

  const [linkMutation] = useMutation(LinkArtistToYoutubeMusicDocument, {
    refetchQueries: [{ query: GetUnlinkedArtistsDocument, variables }],
  });

  const handleLink = useCallback(
    async (artistId: number, channelId: string) => {
      try {
        const { data: result } = await linkMutation({
          variables: { artistId, channelId },
        });
        const outcome = result?.linkArtistToYoutubeMusic;
        if (outcome?.success) toast.success(outcome.message);
        else toast.error(outcome?.message ?? 'Failed to link artist');
      } catch (e) {
        toast.error(e instanceof Error ? e.message : 'Failed to link artist');
      }
    },
    [linkMutation, toast]
  );

  const handleSearchWithReset = useCallback(
    (query: string) => {
      handleSearchChange(query);
      setPage(1);
    },
    [handleSearchChange]
  );

  return {
    artists: data?.unlinkedArtists?.items ?? [],
    totalCount: data?.unlinkedArtists?.pageInfo?.totalCount ?? 0,
    totalPages: data?.unlinkedArtists?.pageInfo?.totalPages ?? 1,
    loading,
    error,
    page,
    setPage,
    pageSize: PAGE_SIZE,
    searchTerm,
    searchQuery,
    handleSearchChange: handleSearchWithReset,
    handleLink,
  };
}
