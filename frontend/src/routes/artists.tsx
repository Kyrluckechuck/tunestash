import React from 'react';
import { createFileRoute } from '@tanstack/react-router';
import { InlineSpinner } from '../components/ui/InlineSpinner';
import { PageSpinner } from '../components/ui/PageSpinner';
import { Tabs } from '../components/ui/Tabs';

// Layout & shared components
import { PageContainer } from '../components/layout/PageContainer';
import { PageHeader } from '../components/layout/PageHeader';
import { DataTable } from '../components/common/DataTable';
import { FilterBar } from '../components/common/FilterBar';

// Artists components
import { ArtistFilters } from '../components/artists/ArtistFilters';
import { ArtistsTable } from '../components/artists/ArtistsTable';
import { YoutubeMusicLinkingSection } from '../components/artists/YoutubeMusicLinkingSection';

// Hooks
import { useArtistsPage } from '../hooks/useArtistsPage';
import { useColumnPreferences } from '../hooks/useColumnPreferences';

function Artists() {
  const { tab } = Route.useSearch();
  const activeTab = tab || 'library';
  const navigate = Route.useNavigate();
  const setActiveTab = (tab: string) => {
    navigate({ search: { tab } });
  };

  const { visibleColumns, toggleColumn } = useColumnPreferences(
    'tunestash:artists:columns',
    ['lastSynced', 'lastDownloaded']
  );

  const {
    // Data
    artists,
    totalCount,
    totalPages,
    loading,
    error,
    isRefreshing,
    isInitialLoading,

    // Pagination
    page,
    setPage,

    // Filters & sorting
    filter,
    hasUndownloadedFilter,
    searchQuery,
    pageSize,
    sortField,
    sortDirection,

    // Mutation states
    mutatingIds,
    pulseIds,
    errorById,
    syncMutatingIds,
    downloadMutatingIds,
    retryMutatingIds,

    // Handlers
    handleFilterChange,
    setHasUndownloadedFilter,
    setSearchQuery,
    setPageSize,
    handleSort,
    handleTierChange,
    handleSyncArtist,
    handleDownloadArtist,
    handleRetryFailedSongs,
    handleSyncAllTrackedArtists,
    handleDownloadAllTrackedArtists,
  } = useArtistsPage();

  const tabs = [
    { id: 'library' as const, label: 'Library' },
    { id: 'link-ytmusic' as const, label: 'Needs linking' },
  ];

  // Show loading state on initial load (library tab only)
  if (activeTab === 'library' && isInitialLoading && !artists.length) {
    return (
      <PageContainer>
        <PageHeader
          title='Artists'
          subtitle='Manage and track your favorite artists'
        />
        <Tabs activeTab={activeTab} tabs={tabs} onChange={setActiveTab} />
        <PageSpinner message='Loading artists...' />
      </PageContainer>
    );
  }

  return (
    <PageContainer>
      <PageHeader
        title='Artists'
        subtitle='Manage and track your favorite artists'
      >
        {activeTab === 'library' && (
          <div className='flex items-center gap-3'>
            {isRefreshing && <InlineSpinner label='Updating...' />}
            <button
              onClick={handleSyncAllTrackedArtists}
              disabled={loading}
              className='px-4 py-2 bg-blue-600 text-white rounded-md hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors'
            >
              Sync All Tracked Artists
            </button>
            <button
              onClick={handleDownloadAllTrackedArtists}
              disabled={loading}
              className='px-4 py-2 bg-green-600 text-white rounded-md hover:bg-green-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors'
            >
              Download All Tracked Artists
            </button>
          </div>
        )}
      </PageHeader>

      <Tabs activeTab={activeTab} tabs={tabs} onChange={setActiveTab} />

      {activeTab === 'library' && (
        <>
          <FilterBar
            searchQuery={searchQuery}
            onSearchChange={setSearchQuery}
            pageSize={pageSize}
            onPageSizeChange={setPageSize}
            totalCount={totalCount}
            currentCount={artists.length}
            searchPlaceholder='Search artists...'
          />

          <ArtistFilters
            currentFilter={filter}
            onFilterChange={handleFilterChange}
            hasUndownloadedFilter={hasUndownloadedFilter}
            onHasUndownloadedChange={setHasUndownloadedFilter}
          />

          <DataTable
            data={artists}
            loading={loading}
            error={error}
            totalCount={totalCount}
            pageSize={pageSize}
            page={page}
            totalPages={totalPages}
            onPageChange={setPage}
            emptyMessage='No artists found'
            loadingMessage='Loading artists...'
            errorMessage='Error loading artists'
          >
            <ArtistsTable
              artists={artists}
              sortField={sortField}
              sortDirection={sortDirection}
              onSort={handleSort}
              onTierChange={handleTierChange}
              onSyncArtist={handleSyncArtist}
              onDownloadArtist={handleDownloadArtist}
              onRetryFailedSongs={handleRetryFailedSongs}
              visibleColumns={visibleColumns}
              onToggleColumn={toggleColumn}
              loading={loading}
              mutatingIds={mutatingIds}
              syncMutatingIds={syncMutatingIds}
              downloadMutatingIds={downloadMutatingIds}
              retryMutatingIds={retryMutatingIds}
              errorById={errorById}
              pulseIds={pulseIds}
            />
          </DataTable>
        </>
      )}

      {activeTab === 'link-ytmusic' && <YoutubeMusicLinkingSection />}
    </PageContainer>
  );
}

export const Route = createFileRoute('/artists')({
  component: Artists,
  validateSearch: (search: Record<string, unknown>) => ({
    tab: search.tab as string | undefined,
  }),
});
