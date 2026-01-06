/**
 * Configuration defaults for the chatbot widget
 */

const DEFAULT_CONFIG = {
    // Backend API
    apiUrl: 'http://localhost:8000',
    
    // Session management
    sessionExpiryDays: 7,
    sessionStorageKey: 'chatbot_session',
    
    // UI/UX
    position: 'bottom-right', // 'bottom-right' or 'bottom-left'
    primaryColor: '#667eea',
    theme: 'light', // 'light' or 'dark'
    
    // Messages
    placeholder: 'Type your message...',
    greeting: 'Hi! How can I help you today?',
    sendButtonText: 'Send',
    
    // Widget dimensions
    width: '380px',
    height: '600px',
    
    // Animation
    animationDuration: 300, // ms
    
    // Polling/retry
    retryAttempts: 3,
    retryDelay: 1000, // ms
};

// Export for use in other modules
window.ChatbotConfig = DEFAULT_CONFIG;
