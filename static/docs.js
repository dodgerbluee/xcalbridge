'use strict';

document.addEventListener('DOMContentLoaded', () => {
    window.SwaggerUIBundle({
        url: '/openapi.json',
        dom_id: '#reference',
        validatorUrl: null, // it would send the address of this app to a website
        requestInterceptor: request => {
            request.headers['X-CSRF-Token'] = document.querySelector('meta[name="request-token"]').content;
            return request;
        },
    });
});
