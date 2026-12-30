// When the session has expired, API calls return 401: go to the login page instead of showing errors.
const fetchWithoutLoginCheck = window.fetch.bind(window);

window.fetch = async (...args) => {
    const response = await fetchWithoutLoginCheck(...args);
    if (response.status === 401) {
        window.location.assign('/login?next=' + encodeURIComponent(window.location.pathname));
    }
    return response;
};
